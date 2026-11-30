# Code Review Fix Plan — for findings in docs/CODE_REVIEW.md (§12–§14)

**Source:** consolidated findings from `docs/CODE_REVIEW.md`
(§12 N-01…N-15, §13 N-16…N-20, §14 R-01…R-09).
**Status:** plan only — nothing in `src/` has been changed yet and
nothing is committed. Every item waits for explicit go-ahead.

**Ground rules honored:** Python in Google style with 2-space indent
(`.style.yapf` via the `format_file` tool with the yapf formatter),
C++ with clang-format (Google style), Ruff validation under the
project config with no silencing comments, tests use public interfaces
only (no poking `_`-prefixed internals), no `Co-Authored-By:` lines,
and no git commit until the diff is reviewed and approved.

---

## Priority 0 — P1 correctness bugs (small, verified diffs; fix first)

### F-01 · R-01 — Escape FTS5 tokens in `_search_text`; degrade in the engine
- **Where:** `src/ai_librarian/storage/sqlite_store.py` (`_search_text`,
  ~line 226) and `src/ai_librarian/query/engine.py` (`SearchEngine.search`).
- **Problem:** tokens are split on whitespace and joined with `" OR "`
  without escaping; any parenthesis, quote, or bare operator
  (`AND`/`OR`/`NOT`) raises `sqlite3.OperationalError` straight through
  `SearchEngine.search` into the MCP tool (raw traceback to the agent).
  Repro: `.chatty/scratch/r4/probe_fts.py`, `probe_engine_fts.py`.
- **Fix:**
  1. `_search_text`: for each whitespace token, escape embedded `"`
     (`tok.replace('"', '""')`), wrap in double quotes, join with
     `" OR "`. This makes every user input a legal FTS5 query.
  2. `SearchEngine.search`: wrap the lexical-leg call in
     `try/except sqlite3.Error` and fall back to vector-only recall
     with a warning (consistent with the documented degradation story).
- **Tests (public API only):** extend `tests/python/test_storage_sqlite.py`
  with `test_search_text_operator_and_paren_tokens_are_safe` and
  `test_search_text_quoted_tokens_still_match`; extend
  `tests/python/test_query_engine.py` with a degradation test using a
  store stub raising `sqlite3.OperationalError` (public seam: IndexStore).
- **Size:** ~15 lines + tests.

### F-02 · R-02 — Clean dangling `symbol_dependencies` rows on delete
- **Where:** `src/ai_librarian/storage/sqlite_store.py`
  (`delete_symbol` ~line 329, `delete_package` ~line 365).
- **Problem:** incoming dependency rows referencing a deleted symbol
  (and all dependency rows of a deleted package's symbols) survive, so
  summarize prompts see stale "(no summary yet)" deps and the fetcher
  attaches empty entries. Repro: `.chatty/scratch/r4/probe_orphan.py`.
- **Fix:** in `delete_symbol`, also run
  `DELETE FROM symbol_dependencies WHERE dependency_id = ?`; in
  `delete_package`, delete rows for the package's symbol ids (both
  columns) before deleting the symbols.
- **Tests:** extend `tests/python/test_storage_sqlite.py`:
  `test_delete_symbol_clears_incoming_edges` and
  `test_delete_package_clears_dependency_rows` (via the public
  `dependencies()`/`scan()` API).
- **Size:** ~8 lines + tests.

### F-03 · R-03 — Attach corrective feedback on JSON *parse* failures
- **Where:** `src/ai_librarian/llm/gateway.py` (`chat_json`,
  ~lines 203–231).
- **Problem:** `corrective` is only set in the validator branch, so a
  pure parse failure retries with the identical prompt until
  `JSON_RETRY_LIMIT` trips — contradicting the module docstring and
  wasting all three retries on weak local models (the exact case the
  design targets). Repro: `.chatty/scratch/r4/probe_chat_json.py`
  (PROMPTS_IDENTICAL=True).
- **Fix:** in the parse-failure branch set
  `corrective = "the reply was not parseable JSON"` (plus the
  `_extract_json` failure detail) before `continue`; also delete the
  no-op `except GatewayError as exc: raise exc` handler
  (~lines 219–220).
- **Tests:** extend `tests/python/test_llm_gateway.py` with
  `test_chat_json_parse_failure_uses_corrective_prompt` (queue two bad
  replies; assert via the FakeLLM invocation hash that the second
  prompt differs from the first).
- **Size:** ~6 lines + test.

---

## Priority 1 — P2 behavioral defects (next)

### F-04 · R-04 — Guard the unlocked deferred-ledger read
- **Where:** `src/ai_librarian/indexer/pipeline.py` (`_process_item_inner`,
  line ~838).
- **Problem:** `self._deferred.get(tuple(members))` reads the ledger
  without `_deferred_lock` while worker threads mutate it
  (ThreadPoolExecutor); can raise
  `RuntimeError: dictionary changed size during iteration` in a worker,
  surfacing as a spurious item failure.
- **Fix:** replace the direct `.get` with a lock-guarded read (add a
  tiny `_deferred_lookup(members)` helper that takes the lock and
  returns the entry or None).
- **Tests:** existing pipeline tests cover behavior; add
  `test_deferred_lookup_thread_safe` exercising concurrent
  mark/clear/lookup through the public `run()` path with a
  deterministic FakeLLM failure script.
- **Size:** ~10 lines.

### F-05 · R-05 + N-08 — Honor injected websearch services and gateway in the CLI
- **Where:** `src/ai_librarian/cli.py` (`_index_one` lines ~74–117).
- **Problem:** `_index_one` ignores/overwrites its injected
  `web_searcher`/`fetch_url_fn` (lines 106–109) and builds **two** fresh
  `LLMGateway`s per package (lines 98 and 111); `_websearch_tools`'s
  "built once per run, shared" contract is dead code; backend rate
  limits are re-primed per package.
- **Fix:** thread one gateway + one `(searcher, fetch)` pair from
  `_run_auto_index`/`main` through the existing parameters; delete the
  local reconstructions at lines 106–109 (and reuse the caller's
  gateway for `generate_install_spec`).
- **Tests:** extend `tests/python/test_cli.py` with a test asserting
  the *same* gateway/searcher object identity is passed into
  `IndexPipeline` for multiple packages (monkeypatch `IndexPipeline`
  with a spy wrapper — public class, no internals).
- **Size:** ~25 lines.

### F-06 · R-06/R-07/R-08 — InstallSpec name scanner hardening (one module)
- **Where:** `src/ai_librarian/indexer/install_spec.py`
  (`_pip_names`, `_manager_names`, `_strip_version_specifiers`).
- **Problem (all reproduced in `.chatty/scratch/r4/probe_install2.py`):**
  1. `vcpkg install --triplet x64-windows zlib` records a phantom
     `x64-windows` dependency (option *values* collected as names).
  2. `conan ... -o zlib/*:shared=True` yields a duplicate `zlib` name.
  3. `pip install git+https://...#egg=y` records **no** dependency at
     all while installing `y`.
  4. `_strip_version_specifiers("pip install pkg>=1.0")` leaves the
     bare version token `1.0` (and apt keeps a stray `(`).
- **Fix:** one module-scoped table of "options that consume a following
  value" per manager (`--triplet`, `-o`, `--option`, `--build-folder`,
  `-e`, …) and skip their value tokens; parse `#egg=` fragments and
  PEP 508 direct references (`name @ …`) in `_pip_names`; strip the
  version *content together with* the operator in
  `_strip_version_specifiers` (regex `(?<![\w)])([><=!~]+|[-a-zA-Z]+\()?
  [\d.]+[a-z0-9+._-]*\)?` — implemented as two focused regexes, pip and
  apt, with tests).
- **Tests:** extend `tests/python/test_install_spec_generation.py`
  with the four probe cases (public `_build_install_spec`-level tests,
  not private function pokes — assert on the produced `InstallSpec`
  names).
- **Size:** ~35 lines + tests.

### F-07 · N-16 — Wire the documented `backend_urls` override for brightdata
- **Where:** `src/ai_librarian/websearch/search.py`
  (`BrightDataSearch.__init__` ~line 241) and
  `src/ai_librarian/service.py` (`websearch_services`).
- **Problem:** `config.websearch.backend_urls.brightdata` is validated
  but silently ignored (N-16); the superproxy deployment pattern in
  `config.example.yaml` cannot work for brightdata.
- **Fix:** add `endpoint=None` to `BrightDataSearch.__init__` and pass
  the configured URL in `websearch_services` (mirror the existing
  per-backend wiring for tavily/serper).
- **Tests:** extend `tests/python/test_websearch.py` and
  `tests/python/test_service_websearch.py`.
- **Size:** ~6 lines + tests.

### F-08 · N-17 — Accept list-typed config values from environment
- **Where:** `src/ai_librarian/config.py` (`_materialize_env_tree` /
  list validators).
- **Problem:** `AI_LIBRARIAN_WEBSEARCH__BACKENDS='["tavily"]'` and any
  comma form hard-fail; env cannot configure list keys at all while the
  CLI override path can (`ast.literal_eval`).
- **Fix:** in `_materialize_env_tree`, when the merged value is a
  string and the corresponding default/validator expects a list, accept
  both a JSON array and a comma-separated string (split+strip).
- **Tests:** extend `tests/python/test_config.py` with the three
  N-17 matrix rows asserting success instead of `ConfigError`.
- **Size:** ~15 lines + tests.

---

## Priority 2 — P3 polish and hardening (last)

### F-09 · R-09 — Validate `messages` type at the tool-loop boundary
- **Where:** `src/ai_librarian/llm/gateway.py` (`chat_with_tools`).
- **Fix:** `if not isinstance(messages, list):` raise a clear
  `GatewayError` (or coerce a str into a single user message) before
  consuming rate-limiter budget.
- **Tests:** extend `tests/python/test_llm_toolloop.py`.
- **Size:** ~5 lines.

### F-10 · N-03 — Close the SSRF IPv6 ULA/link-local gap (two-line fix)
- **Where:** `src/ai_librarian/websearch/guard.py` (`_FORBIDDEN_RANGES`).
- **Fix:** add `ipaddress.ip_network("fc00::/7")` and
  `ipaddress.ip_network("fe80::/10")` (plus `"fec0::/10"` for the
  deprecated site-local range).
- **Tests:** extend `tests/python/test_websearch.py` with
  `[fe80::1]`/`[fc00::1]`/`[fd12::1]` rejection cases.
- **Size:** 3 lines + tests.

### F-11 · N-05 — Git clone host allowlist + `file:` opt-in
- **Where:** `src/ai_librarian/indexer/source_loader.py`
  (`parse_remote_target`, `_clone`) + `config.py` (new
  `git_clone_hosts` key, default "*" for the CLI-only present).
- **Fix:** reject non-allowlisted hosts with a `SourceLoadError`
  naming the config key; require an explicit
  `git_allow_file_targets: true` for `file:` URLs. Document both in
  `config.example.yaml`.
- **Tests:** extend `tests/python/test_source_loader.py`.
- **Size:** ~40 lines + tests + config plumbing.

### F-12 · N-01 (remaining half) — N-01's `ValueError`-on-empty-query
- **Where:** covered together with F-01 in the engine guard; no
  separate change once F-01 lands.

### F-13 · N-06 — C++ websearch lane language fix
- **Where:** `src/ai_librarian/indexer/pipeline.py`
  (`_websearch_stage` ~line 493).
- **Problem:** C++ include roots are websearched with a hardcoded
  "python library" query template; bracketed includes produce garbage
  roots (`raw.split(".")[0]`).
- **Fix:** branch the query template on the language prefix of the
  mapping key (`cpp:` → `"{root} C++ library {apis}"`); sanitize
  bracketed includes by stripping `<...>` before root extraction and
  splitting on `/`.
- **Tests:** extend `tests/python/test_indexer_pipeline.py` with a
  C++-imports package fixture asserting the lane query (via the
  scripted `WebSearch` double).
- **Size:** ~20 lines + tests.

### F-14 · N-18 — Dead code cleanup
- **Where:** `graph.py` (`_class_names`), `gateway.py` (`schema_hint`),
  `install_spec.py` (dead `method` re-assignment), plus documenting
  `set_completed`/`is_completed` as the freshness API for `auto-index`
  (currently write-only) or wiring `is_completed` into
  `_auto_index_candidates`.
- **Fix:** delete `_class_names`; wire `schema_hint` into the
  pipeline validators that already state a JSON shape or remove the
  parameter; remove the dead re-assignment.
- **Size:** ~10 deletions, no behavior change.

### F-15 · N-09 — Typed dimension mismatch error
- **Where:** `src/ai_librarian/storage/sqlite_store.py`
  (`upsert_symbol`) — length-check the embedding against the store's
  configured dimension before the vec0 INSERT and raise a typed
  boundary error; the pipeline's `_EmbeddingError` handler then
  classifies it as embed-deferred instead of a generic failure.
- **Size:** ~8 lines + a store test.

### F-16 · N-11/N-13/N-19/N-20 — Small consistency items
- `attempts`-based circuit-breaker in the repair loop (stop
  re-submitting an item whose last_error repeats unchanged).
- `search_library_tool`: convert `ValueError` to `ToolError` for
  symmetry with `fetch_symbol_source_tool`.
- Delete the dead `from __future__ import annotations` imports (5
  files) per the recorded team rule.
- One-line doc note in both `logging_setup.py` copies stating the
  vendoring/sync policy.

---

## Execution order and checkpoints

1. **Batch A (Priority 0):** F-01, F-02, F-03 — three independent
   modules, no interdependencies. After each: `format_file` (yapf),
   `ruff check`, targeted pytest module, then full suite.
2. **Batch B (Priority 1):** F-04 → F-05 → F-06 → F-07 → F-08.
   F-06 touches three functions in one file; keep it one commit-sized
   change set for review coherence.
3. **Batch C (Priority 2):** F-09…F-16 in listed order.
4. Every batch ends with: full `pytest tests/python`, `ruff check src
   tools tests`, `clang-format` check on `cpp/`, and a unified diff
   presented for review — **no git commit until you approve**.

## Explicitly deferred (needs a design decision, not a code fix)

- Splitting `IndexPipeline` (N-08/Annotation 6/39/44) — large refactor;
  propose separate plan with stage-extraction boundaries before code.
- `storage/keys.py` centralization (N-18/Annotation 45) — mechanical
  but wide; safe to do after Batch B.
- Config-loader class extraction (Annotation 37) — cosmetic; schedule
  with the pipeline refactor.
