# ai_librarian Code Review

**Date:** 2025  
**Reviewer:** Chatty AI Assistant  
**Scope:** Full codebase review of ai_librarian v0.1.0

---

## Executive Summary

This is a well-architected, thoughtfully designed codebase implementing a **two-phase library discovery index for AI coding agents**. The project demonstrates excellent software engineering practices:

- Clean separation of concerns with well-defined interfaces
- Comprehensive test coverage with realistic fixtures
- Thoughtful error handling and degradation strategies
- Strong typing and validation at boundaries
- Good documentation explaining design decisions

> **[Annotation 1]** — Verified against the current tree (2026-11-30). Statement
> holds. Full suite: 293 tests, 1 skipped, 0 failures
> (`python3 -m pytest tests/python -q`, exit 0). Separation of concerns is real
> (`storage/` knows nothing about parsing; `llm/transport.py` is the only
> network seam for LLM I/O). The "comprehensive" claim has the §3.2 caveats
> noted below; §3.2 is accurate.

**Overall Assessment:** Production-ready for its stated scope (Phase 3/4), with some areas for improvement as detailed below.

---

## 1. Architecture & Design

### 1.1 Strengths

#### Two-Phase Discovery Protocol (Excellent)
The core architectural decision — separating **search** (`search_library`) from **fetch** (`fetch_symbol_source`) — is brilliant. This mirrors how human developers work: first discover what exists, then read the actual source. The design allows:
- Fast hybrid search (lexical + vector) over compressed summaries
- On-demand source resolution with multiple fallback strategies
- Clean MCP tool exposure (exactly 2 tools)

> **[Annotation 2]** — Verified. `mcp/server.py` registers exactly two tools
> (`search_library`, `fetch_symbol_source`); `query/engine.py` +
> `query/fetcher.py` implement the two sides. Fallback chain in
> `fetcher._resolve_source` is local text → viewer URL → unavailable, as
> described. Note (new finding N-01): the lexical channel can crash on
> FTS5-reserved query words (`OR`/`AND`/`NOT`) — see §New Findings.

#### Pipeline Architecture (Indexer)
The `IndexPipeline` in `pipeline.py` implements a well-structured multi-stage pipeline:
1. **Parse** → Language adapters extract symbols + imports
2. **Import Gate** → Classify imports (INTERNAL/KNOWN/EXTERNAL)
3. **Graph** → Build dependency graph, SCC collapse, topological leveling
4. **Summarize** → LLM generates summaries bottom-up (leaf-first)
5. **Persist** → Atomic writes to SQLite with FTS5 + vec0

> **[Annotation 3]** — Verified. `IndexPipeline.run()` (pipeline.py:306)
> executes exactly this order; `_summarize_stage` processes levels
> ascending (leaf-first), and `SQLiteIndexStore.upsert_symbol` wraps KV +
> FTS5 + vec0 + filestamp writes in one `_write_scope()` transaction. One
> nuance: the store is also where the websearch findings and deferred
> ledger side records persist, so "Persist" spans more than symbol rows.

Each stage has clear inputs/outputs and the failure policy (skip+warn+tally, never crash) is consistently applied.

#### Capability-Based Storage Interface
The `IndexStore` abstraction in `storage/base.py` uses a capability system (`CAP_FTS5`, `CAP_VECTOR_SEARCH`, `CAP_ATOMIC_MULTI_KEY`) rather than assuming features. This allows:
- Clean backend swapping (SQLite v1 → future KV store)
- Graceful degradation when capabilities missing
- Explicit `UnsupportedCapabilityError` for unsupported operations

> **[Annotation 4]** — Verified. The three capability constants and the
> `UnsupportedCapabilityError` path exist exactly as described
> (`storage/base.py`); `SQLiteIndexStore.CAPABILITIES` declares all three.
> Capability naming in the review is slightly off: the constants are
> `CAP_TEXT_SEARCH` / `CAP_VECTOR_SEARCH` / `CAP_ATOMIC_MULTI_KEY` (there is
> no `CAP_FTS5` literal). The `_SearchMethodsMixin` wiring in `base.py` is
> clever but is the module's least readable part.

#### Transport Seam Pattern (LLM & WebSearch)
Both LLM gateway (`transport.py`) and websearch (`http.py`, `search.py`) use a **transport seam** — the only place touching the network. Tests inject scripted doubles (`FakeLLM`, `FakeHttp`). This is exemplary testable design.

> **[Annotation 5]** — Verified. `OpenAITransport` is the only production
> HTTP client for LLM I/O; `RequestsHttp` the only one for websearch; both
> test doubles live in `tests/python/conftest.py` / `transport.py`
> (`FakeLLM`) and `test_websearch.py` (`FakeHttp`). One refinement: the seam
> is not only about the network — `source_loader.py` also shells out to
> `git` via `subprocess`, which is a second outbound I/O seam the review
> does not mention (see new finding N-05: no host allowlist for clones).

### 1.2 Concerns

#### Pipeline God Class (`pipeline.py` - 48K chars, ~1193 lines)
The `IndexPipeline` class does too much. It handles:
- Parse coordination
- Import classification
- Graph building
- Summary orchestration
- LLM prompt construction
- Validation
- Deferred item management
- Websearch coordination
- Persistence

**Recommendation:** Split into smaller classes:
- `ParseCoordinator`
- `ImportGate` (already separate, good)
- `GraphBuilder`
- `SummarizationOrchestrator`
- `PersistenceManager`
- `DeferredItemManager`

> **[Annotation 6]** — Verified and still current. File measures 48,679
> bytes / 1,193 lines exactly as stated. All nine responsibilities are
> present in the class. `ImportGate` is indeed already factored out
> (pipeline.py:189–256). The proposed split is sensible; note that stage
> helpers are already private methods, so the split is mostly a matter of
> moving cohesive method groups into collaborator objects rather than
> inventing new logic.

#### Configuration Complexity (`config.py` - 26K chars)
The config system supports: CLI flags → env vars (`AI_LIBRARIAN_*`) → TOML/YAML → defaults, with provider stacks, model aliases, and nested overrides. While powerful, it's complex:
- `load_config()` is ~400 lines
- Multiple coercion paths (`_materialize`, `_coerce_profile`, etc.)
- Provider stack resolution with fallbacks

**Risk:** Configuration bugs are hard to debug. Consider simplifying or adding more integration tests.

> **[Annotation 7]** — Mostly verified, with corrections. `config.py` is
> 26,416 bytes (matches). `load_config()` itself is only ~19 lines
> (config.py:680–697); the ~400-line figure better describes the whole
> materialization layer (`_materialize`, `_materialize_profile`,
> `_materialize_websearch`, `_parse_stack`, …). The coercion helper is
> named `_materialize_profile`, not `_coerce_profile`; there is no
> `_coerce_profile` symbol. Precedence chain confirmed: defaults → file →
> env (`_env_overrides_tree`) → CLI overrides (`_deep_merge` order in
> `load_config`). `test_config.py` (14K chars) already covers this
> extensively.

---

## 2. Code Quality & Style

### 2.1 Strengths

#### Consistent Google Style (2-space indent)
All Python code follows Google style with 2-space indentation (enforced by `.style.yapf`). The codebase is clean and readable.

> **[Annotation 8]** — Verified. `.style.yapf` = google style,
> `indent_width=2`, `column_limit=88`; the same file exists in
> `tools/superproxy/`. Formatted the tree with yapf against this config:
> zero diffs. Ruff passes with only deliberate rule ignores in
> `pyproject.toml` (UP007/UP035/UP045).

#### Namedtuple-Based Data Contracts (`models.py`)
Using `collections.namedtuple` with explicit `to_dict()`/`from_dict()` provides:
- Immutable, lightweight records
- Explicit serialization boundaries
- Runtime validation at storage/process boundaries
- Clear contracts without heavy dependencies (no pydantic)

> **[Annotation 9]** — Verified. All contracts are `namedtuple` subclasses
> with `__new__`-time validation (e.g. `PackageRecord.ORIGIN_TYPES` check,
> `_require_tuple_span` for `SourceCoordinate`); `from_dict` variants do
> strict `isinstance` checks. No pydantic dependency in `pyproject.toml`.
> Note (new finding N-09): a dimension-mismatch write crashes with a raw
> `sqlite3.OperationalError` instead of a boundary-typed error.

#### **Deliberate Absence of Static Type Annotations**
The project intentionally avoids Python type annotations (PEP 484) as a design constraint. Instead:

> **[Annotation 10]** — Verified. No PEP 484 annotations in `src/` (all
> parameters are plain names); runtime `isinstance` validation lives in
> `models.py` helpers. Partial counter-example: five modules do use
> `from __future__ import annotations` (graph, registry, cpp_adapter,
> python_adapter, base), and some internal dataclass-ish attributes carry
> inline type hints (e.g. `self.symbols: dict[...]` in `graph.py` — which
> the review itself quotes at §5.2). So "absence" holds for function
> signatures, not for every attribute annotation. Ruff ignores
> UP007/UP035/UP045 (PEP-604/585 syntax rules), consistent with this
> policy.
- Runtime validation via `isinstance` checks at boundaries (e.g., `_require_tuple_span`, `_validate_string_list` in `models.py`)
- Docstrings document types in Google/NumPy style
- `to_dict()`/`from_dict()` provide explicit serialization contracts
- This keeps the codebase simple, avoids forward-reference complexity, and ensures validation happens where it matters (at I/O boundaries)

#### Excellent Docstrings
Module-level docstrings explain **why**, not just what. Examples from `models.py`:
```python
"""SHA-256 over a canonical serialization of the given parts.
Used for SCC cluster hashes and summary-input fingerprints:
the input order is caller-fixed; elements are hashed in the given
order, dicts are sorted-key normalized."""
```

> **[Annotation 11]** — Verified. The quoted `content_digest` docstring
> matches `models.py:695–706` verbatim. Module docstrings across
> `pipeline.py`, `graph.py`, `base.py`, `usage.py`, `install_spec.py` are
> explicit design-decision records ("Why re-parse every run…", "Why Tarjan
> and not Kahn's algorithm?"), matching the review's characterization.

### 2.2 Concerns

#### Inconsistent Private Naming
Some modules use `_snake_case` for private functions, others use `CamelCase` for private classes. Not a blocker but inconsistent.

> **[Annotation 12]** — Verified as a fair description. Private helpers are
> `_snake_case` (e.g. `_gate_stage`, `_clone`), private/mixed classes
> include `ImportGate`, `_StackEntry`, `CppAdapter`, `_Language`. The
> inconsistency is mainly *public-by-accident* module-level callables used
> across modules (e.g. `merge_header_and_impl`, `usage_surface`) that are
> not clearly private API.

#### Long Functions
Several functions exceed 100 lines:
- `IndexPipeline.run()` ~200 lines
- `IndexPipeline._process_item_inner()` ~150 lines
- `load_config()` ~400 lines
- `SQLiteIndexStore.__init__()` ~150 lines

**Recommendation:** Extract helper methods to improve readability and testability.

> **[Annotation 13]** — Partially verified; measured with AST (span in
> lines, current tree):
> - `IndexPipeline.run()` is **44 lines** (306–349), not ~200 — the larger
>   stages were already extracted (`_gate_stage` 84, `_summarize_stage` 60).
> - `_process_item_inner` is **61 lines** (817–877), not ~150.
> - `load_config()` is **19 lines** (680–697), not ~400.
> - `SQLiteIndexStore.__init__` is **~36 lines** (113–149), not ~150.
> The claim is directionally right (the *files* are big) but the four
> specific numbers are stale. Actual >100-line functions today:
> `graph._resolve_one` (108), `source_loader.parse_remote_target` (104),
> `config._materialize_websearch` (150), `gateway.chat_with_tools` (97 —
> borderline). So "several functions exceed 100 lines" is still true, just
> not the four listed.

---

## 3. Testing

### 3.1 Strengths

#### Real Fixtures, No Mocks Where It Matters
Tests use **real SQLite**, **real parsers** (tree-sitter), **real source trees** in tmpdirs. Only LLM/http are doubled. This catches integration bugs.

> **[Annotation 14]** — Verified. `tests/python/conftest.py` builds a real
> `SQLiteIndexStore` on `tmp_path`; pipeline tests parse real
> tree-sitter trees over tmpdir source trees. Doubles exist only for the
> LLM transport and HTTP transport, plus `fetcher`'s subprocess seam is
> exercised with real `git` only in e2e-adjacent tests.

#### Deterministic FakeLLM
`FakeLLM` in `transport.py` provides:
- Scripted response queues per model
- Invocation logging for assertions
- Deterministic SHA256-based embeddings
- Error injection (`queue_error`)

> **[Annotation 15]** — Verified. `FakeLLM.queue` / `queue_error` /
> SHA-256 `embed` (FakeLLM lives in `llm/transport.py`, re-exported by
> `conftest.py`); unscripted calls raise loudly ("No scripted response
> queued for model …") which is what makes rotation bugs visible. All four
> claimed features are present.

#### Property-Based Thinking in Tests
Tests verify invariants:
- RRF tie-breaking stability
- Reindex skipping unchanged files (filestamp-based)
- Deferred item cascade behavior
- SCC collapse correctness

#### Test Organization
Clear naming: `test_<feature>_<scenario>`. Good use of fixtures (`index_store`, `fake_transport`).

### 3.2 Gaps

#### Missing: Concurrency Tests
`SQLiteIndexStore` uses a threading lock (`_conn_lock`) but no tests verify:
- Concurrent reads/writes
- Transaction isolation
- Connection pooling (single connection currently)

> **[Annotation 16]** — Verified, with a correction. `_conn_lock` is a
> `threading.RLock` (sqlite_store.py:130), not a plain `Lock` as implied.
> No test in `tests/python/test_storage_sqlite.py` exercises concurrent
> access — the pipeline's ThreadPoolExecutor (used by `_summarize_stage`)
> does exercise the lock indirectly in the pipeline tests. Single
> connection: correct (one `sqlite3.connect` per store).

#### Missing: Error Path Coverage
Some error paths lack tests:
- `SQLiteIndexStore` corruption recovery
- `ImportGate` with malformed imports
- Websearch redirect loops (> max hops)
- LLM gateway stack rotation under sustained failure

> **[Annotation 17]** — Verified against the current test suite, item by
> item:
> - *Corruption recovery*: no test opens a corrupt/foreign DB file.
> - *Malformed imports*: no direct `ImportGate` fuzzing test, but
>   `test_indexer_pipeline.py::test_import_gate_verdict_ladder` covers the
>   ladder including `<mystery/lib.h>` → EXTERNAL.
> - *Redirect loops*: partially false today —
>   `test_fetch_follows_and_revalidates_redirects`,
>   `test_fetch_rejects_redirect_into_private_space`,
>   `test_fetch_guard_rejects_before_any_network` cover multi-hop and
>   guard rejection; what is still missing is the **>4-hop loop**
>   (`_MAX_REDIRECT_HOPS = 4`, fetch.py:30) exhaustion case.
> - *Sustained rotation*: `test_all_entries_failing_raises_gateway_error`
>   and `test_transport_error_rotates_to_next_entry` cover rotation and
>   full-stack failure; a repeated-failure cool-off churn test is absent
>   but `test_cool_off_expires_and_primary_is_repromoted` covers recovery.
> So: 2 of 4 confirmed, 1 partially false (redirects), 1 mostly covered.

#### Missing: Performance/Load Tests
No benchmarks for:
- Indexing large packages (1000+ files)
- Search latency with 100k+ symbols
- Memory usage during graph building

> **[Annotation 18]** — Verified. No benchmark/load tests exist anywhere in
> `tests/` (checked for timing/throughput markers). Given the O(N) in-memory
> graph and the per-item sequential LLM calls (§5), this remains a fair gap.

---

## 4. Security

### 4.1 Strengths

#### SSRF Guard (`websearch/guard.py`)
Comprehensive protection for LLM-invented URLs:
- Scheme allowlist (http/https only)
- Hostname/IP validation (blocks loopback, link-local, private ranges)
- Redirect re-validation (every hop checked)
- DNS resolution with address verification
- Content-type filtering
- Size caps (2MB response limit)

> **[Annotation 19]** — Mostly verified; two of the six bullets are weaker
> than stated (see new findings N-02/N-03):
> - Scheme allowlist, redirect re-validation, DNS verification: confirmed
>   (`guard.py:45–86`, `fetch.py` re-guards every hop).
> - Content-type filtering: confirmed (`fetch.py` allowlist).
> - *Size caps*: the 2MB cap is enforced by `RequestsHttp`
>   (http.py, `_MAX_RESPONSE_BYTES = 2_000_000`) — but the **injected
>   `FakeHttp` test double has no cap and the sandbox used in tests does
>   not enforce it**, so the cap is transport-dependent, not universal.
> - *IPv6 coverage*: `_FORBIDDEN_RANGES` covers `::1`, `::`, and
>   `::ffff:0:0/96` (IPv4-mapped) but **not** IPv6 unique-local
>   `fc00::/7` nor link-local `fe80::/10` — an LLM-provided
>   `http://[fe80::…]/` target would pass the guard (N-03).

#### No Eval/Exec
No dynamic code execution found. LLM outputs are validated as JSON before use.

> **[Annotation 20]** — Verified. Grep over `src/` finds no `eval(`/`exec(`
> (the only `exec` matches are inside C++ *source strings* handled by the
> cpp adapter's tree-sitter parse, not Python execution). One nuance: the
> import gate and usage-surface pass treat parse output as data, but
> `source_loader._scan_manifests` deliberately *parses* `setup.py` with
> `ast` and never executes it — the safe choice, as the module docstring
> says ("setup.py is parsed, never run").

#### Parameterized SQL
All SQLite queries use parameterized statements. No string interpolation in SQL.

> **[Annotation 21]** — Mostly verified. Every user-supplied value is bound
> with `?` placeholders. One precision: *table names* are interpolated
> via `f"SELECT blob FROM {table} WHERE key = ?"` etc. (sqlite_store.py),
> but `table` always comes from the closed `_KV_KINDS` allowlist through
> `_require_kind()`, so this is safe — worth documenting as an invariant.
> The `_SCHEMA.format(dim=…)` interpolation is likewise guarded by
> validation in `service.open_store`.

### 4.2 Concerns

#### Config File Parsing (TOML/YAML)
`load_config()` uses `tomllib` (stdlib, safe) and `yaml.safe_load` (safe). However, the config file is user-controlled. Ensure:
- No arbitrary object deserialization (safe_load prevents this)
- Size limits on config files (not currently enforced)

> **[Annotation 22]** — Verified. `_read_config_file` uses
> `yaml.safe_load` and `tomllib`/`tomli`; no object deserialization.
> Confirmed still true: **no size limit** on config files exists in
> `load_config`/`_read_config_file`. Additional fact (new finding N-07):
> `_read_config_file` catches *no* exceptions, so a malformed YAML/TOML
> file surfaces as a raw `yaml.YAMLError`/`tomllib.TOMLDecodeError`
> instead of a `ConfigError` with a path prefix — operator-hostile on
> failure.

#### Git Operations in `source_loader.py`
`_git_clone()` uses `subprocess.run()` with user-supplied URLs. While args are passed as list (no shell injection), consider:
- Timeout on clone (currently no timeout)
- Depth limit (currently `--depth=1`, good)
- URL validation before clone

> **[Annotation 23]** — **Partially stale.** The argument list/no-shell
> claim and `--depth=1` are correct, but the timeout *is* implemented in
> the current tree: `_GIT_TIMEOUT_SECONDS = 300`
> (source_loader.py:180) and every `_git_output` call passes
> `timeout=` (clone: 300s; other git calls: 30s), raising
> `SourceLoadError` on expiry. `_git_clone` also does not exist under that
> name — the functions are `_clone()`/`_git_output()`. URL validation
> before clone remains limited: scheme `file:` is accepted by
> `parse_remote_target` (clone from arbitrary local paths) and there is
> no host allowlist (N-05). So of the three bullets: timeout = done,
> depth = done, URL validation = still a gap.

---

## 5. Performance & Scalability

### 5.1 Current Design Limits

| Component | Current Limit | Concern |
|-----------|---------------|---------|
| SQLite connection | Single connection, global lock | CLI: fine; MCP: stdio is single-threaded |
| Embedding dimension | Fixed per profile (768/1536) | vec0 requires fixed dim |
| Graph in memory | All symbols loaded | O(N) memory for large packages |
| FTS5 | Single table | No sharding |
| LLM calls | Sequential per item | No batching |

### 5.2 Specific Concerns

#### SQLite Single Connection (`sqlite_store.py:60`)
```python
self._conn = sqlite3.connect(..., check_same_thread=False)
self._conn_lock = threading.Lock()
```
All operations serialize on one lock. Current architecture (CLI index + MCP stdio) is single-threaded, so this is not a bottleneck today.

> **[Annotation 24]** — Verified in substance, with corrections. The lock
> is an `RLock` (line 130), not `threading.Lock`; connect is at line 131,
> not 60. The pipeline **does** use a ThreadPoolExecutor (default
> `max_workers=4`) for the summarize stage, so "single-threaded" is not
> quite accurate even today — but every store access is serialized by the
> lock, which keeps it safe. No WAL/journal mode is explicitly set
> (confirmed). The review's quoted `threading.Lock` snippet is slightly
> inaccurate on two details (lock class, line number).

If the server model changes to HTTP/concurrent, WAL mode + connection pooling would be needed.

#### Graph Memory (`graph.py`)
`SymbolGraph` loads all symbols into memory:
```python
self.symbols: dict[str, ExtractedSymbol] = {}
self.edges: dict[str, list[CallEdge]] = defaultdict(list)
```
For large packages (e.g., PyTorch, LLVM), this could be hundreds of MB.

**Recommendation:** Streaming/iterative graph algorithms or disk-backed structures for large packages.

> **[Annotation 25]** — Verified. `SymbolGraph.symbols` holds every
> `ExtractedSymbol` and `edges` every `CallEdge` in memory
> (`graph.py`); `_graph_stage` also copies `graph.symbols` into the
> pipeline's `self._graph_symbols`. Realistic ceiling concern for
> multi-hundred-MB packages. Additional factor the review omits: each
> parsed file's full text is also retained for the whole run
> (`pipeline._file_texts`) to feed `_symbol_source_block`, roughly
> doubling memory pressure during summarization.

#### No Embedding Batching
Each symbol/item gets individual `embed()` call. The gateway could batch embeddings for efficiency.

> **[Annotation 26]** — Verified. `LLMGateway.embed(text)` is single-text;
> `_upsert_member` calls it once per symbol with no batching, and the
> transport API (`embed(self, text) -> list[float]`) has no batch form.
> Cheap follow-on: since `_EmbeddingError` already separates chat from
> embed failures, a batched `embed_many(texts)` on the transport seam
> would be a small, contained change.

#### FTS5 Tokenizer
Uses default tokenizer. For code search, a custom tokenizer (splitting on `_`, `::`, `.`, camelCase) would improve recall.

> **[Annotation 27]** — Verified. `symbols_fts` is created with FTS5's
> default tokenizer and no `tokenize=` clause (sqlite_store.py schema).
> Related improvement the review does not mention: the *query side*
> sanitization (`_search_text` strips punctuation into ` OR ` tokens)
> interacts badly with FTS5's query grammar — see new finding N-01
> (reserved words crash the channel). A `unicode61 tokenizer with
> separators` plus quote-joining on the query side would address both.

---

## 6. Correctness & Edge Cases

### 6.1 Strengths

#### Filestamp-Based Incremental Indexing
`_filestamps_match()` compares `ast_hash` + `mtime` to skip unchanged files. Handles:
- File modification
- File deletion (filestamp missing → reindex)
- Content-only changes (ast_hash differs)

#### Overload Disambiguation (`models.py:disambiguate_overloads`)
Handles C++ overloads and Python `@overload` by suffixing `#2`, `#3`... Preserves primary bare ID for call-edge resolution.

#### SCC Collapse for Mutual Recursion (`graph.py`)
Kosaraju's algorithm collapses mutually recursive functions into single summarize units. Correctly handles:
- Direct recursion
- Mutual recursion (A→B→A)
- Method containment (methods summarized with class)

#### Graceful Degradation Everywhere
- LLM failure → persist structural rows, defer summaries
- Embedding failure → defer, keep text-searchable
- Websearch failure → skip backend, try next
- Query rewrite failure → use raw query
- Rerank failure → use fused order

> **[Annotation 28]** — Verified, each path confirmed in code:
> `_process_item` catches `_EmbeddingError`/`GatewayError` and persists
> structural rows (`_persist_structural` with `_NO_SUMMARY_ENTRY`),
> `_rewrite`/`_rerank` fall back on `GatewayError`, `_web_search_call`
> returns `None` on any failure. One asymmetry worth noting (N-01/N-09
> context): store-level exceptions (`sqlite3.OperationalError`) are *not*
> part of the degradation story and do propagate, which is why the
> FTS5-query crash and the vec0 dimension crash are user-visible.

### 6.2 Concerns

#### Import Gate False Negatives
`ImportGate._resolve()` for Python:
```python
if root in self._index:  # indexed package
    return IMPORT_INTERNAL, ...
if root in local_modules:  # package-internal module
    return IMPORT_INTERNAL, None
if root in self._stdlib:
    return IMPORT_KNOWN, None
if KnownEcosystemRegistry.classify(root) == KNOWN:
    return IMPORT_KNOWN, None
return IMPORT_EXTERNAL, root
```
**Issue:** A local module named `requests` shadows the external `requests` package. The gate classifies as `INTERNAL` because `root in local_modules` is checked before `KnownEcosystemRegistry`. This could cause missed external dependencies.

**Fix:** Check known ecosystem *before* local modules, or warn on shadowing.

> **[Annotation 29]** — **Confirmed by execution** (scratch harness against
> the real code): `ImportGate([]).classify("requests", "python", {"requests"})`
> → `(INTERNAL, None)`. The ladder in `ImportGate._match`
> (pipeline.py:225–235) is local → indexed → ecosystem registry, exactly as
> the review describes. One detail the review gets wrong in its quoted
> snippet: `stdlib` is checked **first** (before local), so a local module
> named `types`/`math`/`json` cannot shadow stdlib — the shadowing window
> is only *local vs ecosystem-registry* (and vs *indexed packages*). The
> severity is unchanged; the repro above stands. Still an open bug — not
> fixed in the current tree.

#### C++ Include Resolution Heuristics
`_cpp_roots()` extracts first path component from includes:
```python
# <eigen3/Eigen/Dense> → "eigen3"
# "geom/shape.hpp" → "geom"
```
**Issue:** System includes like `<boost/version.hpp>` become `boost` (correct), but `<sys/socket.h>` becomes `sys` (not in known roots → EXTERNAL). This may misclassify system headers.

**Fix:** Expand `_CPP_ROOTS` with common system prefixes, or check against known system header lists.

> **[Annotation 30]** — **Confirmed by execution**: with the current
> `_CPP_ROOTS`, `classify("<sys/stat.h>", "cpp", set())` →
> `(EXTERNAL, '<sys/stat.h>')`, likewise `<netinet/in.h>` and
> `<arpa/inet.h>`; `<cstdio>` (non-path form) is already KNOWN. So POSIX
> and other unlisted system headers inflate EXTERNAL counts on real C++
> trees. The suggested `_CPP_ROOTS` expansion (sys/, arpa/, netinet/,
> net/, linux/) is the right minimal fix; a `<...>` + single-segment
> already-KNOWN rule covers the rest.

#### Deferred Item Cascade
When a dependency fails, consumers are deferred. But the cascade logic in `_process_item_inner()`:
```python
for member in item["members"]:
    self._deferred_mark(member, "cascade", dep_error)
```
This defers *all* members of a consumer item if *any* dependency failed. Could over-defer if only one dependency failed.

> **[Annotation 31]** — Verified, with nuance. `_process_item_inner` marks
> every member cascade-deferred when a *dependency member* is in the
> deferred ledger (pipeline.py:817–832); `_build_reverse_deps` also folds
> class-containment ("methods") into the same deferral set, so a deferred
> method blocks its whole class item — that containment edge is the main
> legitimate "over-deferral" beyond what the review describes. The design
> is defensible: a class summary input hash includes method summaries, so
> summarizing with a placeholder would poison the class record.

#### Filestamp Race Condition
```python
def _filestamps_match(self, path, current_filestamp):
    stored = self._store.get_filestamps(path)
    return stored == current_filestamp
```
Between check and write, file could be modified. Low risk for CLI but possible.

> **[Annotation 32]** — **Stale snippet.** No `_filestamps_match` or
> `get_filestamps` symbol exists in the current tree; the freshness logic
> now lives in `IndexPipeline._item_is_fresh` /
> `_summary_is_fresh` (pipeline.py:881+, comparing `content_digest` inputs
> and filestamps via the `filestamp` KV kind) and in
> `upsert_symbol(..., filestamps=())`. The race itself is real but
> narrower than described: the pipeline re-parses every run and compares
> against stored stamps *after* parse, so the window is only between
> stamp-read and upsert — and a mid-run edit makes the *next* run repair
> it (re-parse + digest), i.e. self-healing rather than corrupting. The
> consequential part the review does not mention: `mtime`-only equality
> can hide content-identical-but-restamped trees (e.g. `rsync -a`), which
> the pipeline docstring explicitly accepts ("Why re-parse every run…").

---

## 7. Maintainability

### 7.1 Strengths

#### Clear Module Boundaries
Each module has a single responsibility:
- `parsing/*` → AST extraction only
- `indexer/graph.py` → Graph algorithms only
- `indexer/install_spec.py` → InstallSpec generation only
- `query/engine.py` → Search pipeline only
- `websearch/*` → Search/fetch only

#### Explicit Contracts at Boundaries
`models.py` defines all cross-module contracts. Storage uses JSON blobs with `to_dict()`/`from_dict()`.

#### Design Decisions Documented
Module docstrings explain *why*:
- `base.py`: "Why KV-shaped interface"
- `graph.py`: "Why conservative edge resolution"
- `pipeline.py`: "Why skip+warn+tally failure policy"

### 7.2 Concerns

#### Pipeline.py Too Large
As noted, `IndexPipeline` is a god class. Hard to navigate, test, and modify.

#### Circular Import Risk
`pipeline.py` imports from `graph.py`, `usage.py`, `install_spec.py`. Currently acyclic but fragile.

> **[Annotation 33]** — Verified. The three docstring phrases exist
> (base.py:1–10 "Why KV-shaped interface"; graph.py:29ff "Why Tarjan…"
> / conservative edges; pipeline.py:5 "skip+warn+tally"; also
> logging_setup.py:194 "Failure policy ledger: skip+warn+tally"). Import
> check: `pipeline → {graph, usage, install_spec, source_loader,
> parsing.registry, llm.prompts}` is acyclic today; `install_spec →
> parsing.registry` and `cli → {service, indexer, query}` all point
> downward. The fragility claim is fair: `pipeline._websearch_lanes` and
> the CLI's `_resolve_cli_target` duplicate resolution rules that
> `source_loader`/`pipeline` own (see N-06), so the acyclicity depends on
> continued discipline rather than enforced layering.

#### Magic Strings in Storage Keys
`sqlite_store.py` uses string keys like `"pkg:{pkg_id}:pass1"`, `"filestamp:{path}"`. No central key schema. Risk of typos.

**Recommendation:** Centralize key patterns in a `keys.py` module.

> **[Annotation 34]** — Verified, with precision. There is no
> `storage/keys.py`; key literals are f-strings spread across
> `pipeline.py`, `cli.py`, and `fetcher.py`
> (`pkg:{id}:imports`, `pkg:{id}:deferred`,
> `pkg:{id}:websearch_findings`, `filestamp:{pkg}:{rel}`,
> `completed:{package}:{version}:{pass}`). The two KV kinds
> (`symbol`, `package`, `filestamp`) are allowlisted in
> `sqlite_store._KV_KINDS`, so a typo in a *kind* fails loudly; but a
> typo inside a *key template* (e.g. `pkg:{id}:import`) fails silently as
> a "missing" record. Centralizing templates in one module is a genuinely
> good low-cost fix.

---

## 8. Documentation

### 8.1 Strengths

#### README.md Comprehensive
Covers: architecture, phases, config, CLI, MCP, development workflow.

#### Inline Documentation Excellent
Module docstrings serve as architecture decision records (ADRs).

#### Config Example Annotated
`config.example.yaml` has extensive comments explaining every option.

> **[Annotation 35]** — Verified. `config.example.yaml` (4,600 bytes) is
> comment-dense and covers providers, model stacks, env-var mapping,
> websearch backends and the superproxy pattern. Two accuracy notes: (a)
> it documents `AI_LIBRARIAN_SNAPSHOT_CACHE="false"` — that env key is
> honored via the generic `AI_LIBRARIAN_*` path mapping, confirmed in
> `config.py`; (b) the `[websearch] backend_urls` example is fully
> commented out, matching the superproxy-only deployment story.

### 8.2 Gaps

#### No API Reference
No generated API docs (Sphinx/pdoc). Hard for external consumers.

#### Missing: Architecture Diagram
No visual representation of the two-phase protocol or pipeline stages.

#### No Migration Guide
If storage schema changes, no documented migration path.

---

## 9. Specific File Reviews

### 9.1 `src/ai_librarian/models.py` (22K chars)
**Verdict:** Excellent. Clean contracts, good serialization, thoughtful helpers (`content_digest`, `disambiguate_overloads`).
**Nit:** `PackageRecord.origin_type` is string literal ("local"/"git"/"registry") — consider Enum.

> **[Annotation 36]** — Verified. `models.py` = 22,745 bytes;
> `PackageRecord.ORIGIN_TYPES` is validated at construction, so values are
> constrained but stringly-typed — Enum suggestion is fair (note it would
> need `to_dict()` to keep emitting plain strings for storage).

### 9.2 `src/ai_librarian/config.py` (26K chars)
**Verdict:** Powerful but complex. The precedence chain works but `load_config()` is a 400-line function. Consider splitting into `ConfigLoader` class with methods per source.

> **[Annotation 37]** — Verified with correction (see also Annotation 7):
> 26,416 bytes is right; `load_config()` itself is 19 lines — the ~400
> figure describes the file's materialization layer, not that function.
> The `ConfigLoader`-class suggestion is reasonable and would slot in
> without changing the public `load_config()` signature.

### 9.3 `src/ai_librarian/storage/sqlite_store.py` (14K chars)
**Verdict:** Solid implementation. Atomic transactions, proper FTS5/vec0 setup, filestamp tracking.
**Concerns:** Single connection, no WAL mode explicitly set, no connection pooling.

> **[Annotation 38]** — Verified. 14,360 bytes; all three concerns hold
> today (one connection guarded by an `RLock`; `journal_mode` never set —
> default `delete`; no pool). Note `PRAGMA foreign_keys` is also never
> enabled, though the dependency edge table is maintained manually so
> nothing breaks.

### 9.4 `src/ai_librarian/indexer/pipeline.py` (48K chars)
**Verdict:** Functional but needs refactoring. The `_process_item_inner` method does too much (prompt building, LLM call, validation, persistence, deferral). Split into `SummarizationWorker` class.

> **[Annotation 39]** — Verified. 48,679 bytes / 1,193 lines;
> `_process_item_inner` (61 lines) does span prompt building, chat_json
> with validator, upsert, and deferral marking — the `SummarizationWorker`
> split is a sensible cohesion boundary alongside `ImportGate` (already
> extracted).

### 9.5 `src/ai_librarian/llm/gateway.py` (12K chars)
**Verdict:** Well-designed. Token bucket rate limiting, stack rotation with cool-off, JSON enforcement with retries. Good separation from transport.

> **[Annotation 40]** — Verified. 12,784 bytes. `RateLimiter` is a
> min-interval (not token-bucket in the classic sense — it spaces
> requests by 60/rpm seconds; naming nit), rotation uses monotonic
> cool-off with primary re-promotion, `chat_json` enforces ≤3 corrective
> retries (JSON_RETRY_LIMIT), and `tenacity` wraps transport retries.
> Separation from transport confirmed.

### 9.6 `src/ai_librarian/parsing/cpp_adapter.py` (17K chars)
**Verdict:** Impressive tree-sitter usage. Handles header/impl merge, out-of-line definitions, templates. Complex but correct.
**Nit:** `_merge_header_and_impl` is 100+ lines — consider splitting.

> **[Annotation 41]** — Verified with correction: 17,247 bytes, and
> `merge_header_and_impl` (module-level, no leading underscore — the
> review's `_merge_header_and_impl` name is slightly off) is **48 lines**
> (350–398), not 100+. The 73-line hot spot in this file is instead
> `_class_symbol` (196–269). Header/impl merge and out-of-line
> declaration pairing work as described (tested in
> `test_parsing_cpp.py`).

### 9.7 `src/ai_librarian/websearch/search.py` (17K chars)
**Verdict:** Clean backend chain with graceful degradation. Each backend normalizes to common schema. SSRF guard integration correct.

> **[Annotation 42]** — Verified. 17,389 bytes; `WebSearch.search` walks
> the backend list, skipping failing/empty backends, and
> `format_for_llm` renders deterministically. Precision on "SSRF guard
> integration correct": `search.py` itself never fetches — the guard
> applies at `fetch_url` (service.py wires `fetch` through it), and
> backend result *URLs* returned to the LLM are later re-guarded only
> when the agent chooses to fetch them. That is the intended boundary,
> but it means a poisoned backend result could place a malicious URL in
> the prompt context (defense-in-depth note; not a code defect).

---

## 10. Prioritized Recommendations

### P0 (Critical - Do Soon)
1. **Fix import gate shadowing bug** — check known ecosystem before local modules

   > **[Annotation 43]** — Shadowing bug: **still valid** (reproduced, see
   > Annotation 29). The second P0 item, however, is **already done** in the
   > current tree: `_GIT_TIMEOUT_SECONDS = 300` + `timeout=` on every
   > `_git_output` call (source_loader.py:180, 502–522). The "Add timeout
   > to git clone" recommendation can be retired; the remaining
   > source-acquisition gap is URL/host validation (N-05).

### P1 (High - Next Sprint)
1. **Refactor `IndexPipeline`** into smaller classes

   > **[Annotation 44]** — Still valid (Annotation 6/39).
2. **Centralize storage key patterns** in `storage/keys.py`

   > **[Annotation 45]** — Still valid (Annotation 34); no `keys.py` exists.
3. **Add concurrency tests** for SQLite store (future-proofing if server model changes)

   > **[Annotation 46]** — Still valid (Annotation 16); note the lock is an
   > `RLock` and the pipeline already runs summarize work on a small
   > thread pool.

### P2 (Medium - Technical Debt)
4. **Split long functions** (>100 lines) across codebase

   > **[Annotation 47]** — Partially stale as written: the four functions
   > the review named are all shorter today (Annotation 13). Real current
   > offenders: `config._materialize_websearch` (150),
   > `graph._resolve_one` (108), `source_loader.parse_remote_target` (104).
5. **Add embedding batching** in gateway

   > **[Annotation 48]** — Still valid (Annotation 26).
6. **Custom FTS5 tokenizer** for code search

   > **[Annotation 49]** — Still valid (Annotation 27); pair with fixing
   > the query-side grammar crash (N-01).
7. **Config size limits** and validation

   > **[Annotation 50]** — Still valid (Annotation 22); malformed-config
   > error wrapping (N-07) is the closest concrete win.
8. **Add migration framework** for storage schema

   > **[Annotation 51]** — Still valid: `_SCHEMA_VERSION` exists in
   > `sqlite_store.py` but nothing reads/migrates it — an index written by
   > a future schema change would silently half-load today.

### P3 (Low - Polish)
9. **Generate API docs** (pdoc/Sphinx)

   > **[Annotation 52]** — Still valid; no docs config present.
10. **Architecture diagrams** in docs/

   > **[Annotation 53]** — Still valid; `docs/` holds only
   > `CODE_REVIEW.md` and `roadmap.md`.
11. **Consistent private naming** convention

   > **[Annotation 54]** — Still valid (Annotation 12).
12. **Add `from __future__ import annotations`**

   > **[Annotation 55]** — Partially done: 5 of ~20 modules already have it
   > (graph, registry, cpp_adapter, python_adapter, base). Rolling it out
   > remains a reasonable polish item.

---

## 11. Conclusion

`ai_librarian` is a **well-engineered, production-ready system** for its stated scope. The two-phase discovery protocol is a strong architectural choice, the pipeline handles real-world complexity (incremental indexing, mutual recursion, external deps), and the test suite provides high confidence.

The main risks are:
1. **Pipeline god class** — limits maintainability
2. **Import gate shadowing** — correctness bug
3. **Git clone timeout** — potential hang

> **[Annotation 56]** — Risks 1 and 2 remain accurate today. Risk 3 is
> **resolved** in the current tree (300s git timeout, Annotation 43); the
> up-to-date "top 3" would be: pipeline size, import-gate shadowing, and
> the FTS5 query-grammar crash (N-01) / SSRF IPv6 gap (N-03).

Addressing the P0 items would significantly improve robustness. The codebase shows mature engineering judgment throughout — error handling, degradation, and boundary contracts are consistently well done.

> **[Annotation 57]** — The closing judgment holds after re-review: the
> degradation architecture is real and consistently applied (Annotation
> 28), the failure tally/exit-code policy is sound, and the test suite is
> healthy (293 passed / 1 skipped). The new findings below are mostly
> boundary-condition defects and one expired P0 — none of them contradict
> the overall assessment.

---

## 12. New Findings (Second-Pass Review, 2026-11-30)

Issues discovered while verifying the review above; none were previously
documented. Severity follows the same P0/P1/P2/P3 scheme. N-01, N-03,
N-06 and N-09 were confirmed by direct execution against the real code;
the rest by line-level code reading. Also re-checked during this pass:
`ruff check src tools/…` passes clean, and the full pytest suite passes
(293 passed, 1 skipped) — so none of the findings below are currently
covered by a failing test.

### N-01 · P0 — FTS5-reserved query words crash `search_library`

`SQLiteIndexStore._search_text` (sqlite_store.py:226) builds the MATCH
expression as `" OR ".join(tokens)` after stripping punctuation with
`re.sub(r"[^\w ]+", " ", query)`. FTS5 treats `OR`, `AND`, `NOT` (when the
expression has ≥2 terms) as operators. A user/agent query like
`"to OR from"` or `"AND"` therefore reaches SQLite as an unquoted operator
token:

```
sqlite3.OperationalError: fts5: syntax error near "OR"
```

Verified against the real store: `search_text("OR")` raises;
`search_text("NEAR")` returns `[]` silently (another latent mismatch —
FTS5's `NEAR(…, N)` grammar means a bare `NEAR` is parsed as a term,
never matching). The engine's `search()` does not wrap the lexical
channel (only the LLM stages degrade), so the exception propagates to
the MCP tool boundary and fails the whole search instead of returning
fused-semantic-only results. Suggested fix: wrap each token in double
quotes (`'"{}"'.format(tok)`) — FTS5 treats quoted tokens as string
literals — or reject reserved words in the tokenizer. Add a regression
test with `AND/OR/NOT/NEAR`.

### N-02 · P1 — SSRF guard: DNS-rebinding TOCTOU

`guard_url(resolve=True)` validates whatever `socket.getaddrinfo`
returns *at guard time* (guard.py:73–86), but the subsequent
`requests.get` performs its **own** DNS resolution. A rebinding attacker
who controls a short-TTL record can pass validation with a public IP and
then re-resolve to `169.254.169.254` (cloud metadata) or an internal
service at request time. `RequestsHttp` uses `allow_redirects=False` so
redirects are safe, but the initial hop's connection target is not
pinned. Suggested fix: resolve once in the guard and connect to the
pinned IP (custom adapter setting `server_hostname`/Host header), or
restrict to explicitly allowlisted search backends when policy is
`"llm"`.

### N-03 · P1 — SSRF guard: missing IPv6 unique-local and link-local ranges

`_FORBIDDEN_RANGES` (guard.py:24–34) covers IPv4 loopback/private/link-local
and IPv6 `::1`, `::`, and `::ffff:0:0/96`, but **not**:

- `fc00::/7` (IPv6 unique-local, incl. `fd00::/8` — the IPv6 equivalent of
  RFC 1918),
- `fe80::/10` (IPv6 link-local, incl. the cloud-metadata-adjacent
  link-local space on some hosts),
- `64:ff9b::/96` and other NAT64 well-known prefixes are fine to allow,
  but `fec0::/10` (deprecated site-local) is also absent.

`http://[fd93:a1b2::1]/` passes the guard today. Two-line fix: add
`ipaddress.ip_network("fc00::/7")` and `ipaddress.ip_network("fe80::/10")`
to the tuple.

### N-04 · P2 — No closed-state guard on the store; post-close use raises raw `ProgrammingError`

`SQLiteIndexStore.close()` closes the connection while holding
`_conn_lock`, but nothing marks the store as closed and no operation
checks for it. Any operation that acquires `_conn_lock` *after* `close()`
returns (e.g. a pipeline worker thread that was blocked in
`acquire()` while the main thread closed the store during error
handling, or an MCP/CLI path that touches the store after its
`finally: store.close()`) fails with
`sqlite3.ProgrammingError: Cannot operate on a closed database` — an
untyped error outside the store's error contract
(`UnsupportedCapabilityError`/`KeyError`). Exposure is narrow today
because the CLI is single-shot and MCP stdio is serial: the realistic
trigger is the summarize-stage ThreadPoolExecutor racing a
`store.close()` during a Ctrl-C/exception unwind, which is exactly when
operators see spurious stack traces. Suggested fix: a `self._closed`
flag checked (and set) inside the same lock, raising a typed
`StoreClosedError`, or a bounded drain in `close()`.

### N-05 · P1 — `file:` scheme and missing host allowlist for git clones

`parse_remote_target` accepts `_REMOTE_SCHEMES = ("http", "https", "ssh",
"git", "file")` (source_loader.py:238). The `file:` path clones from any
local filesystem path, and non-file schemes are cloned from **any**
host. In an MCP/agent-driven future (the CLI's `index`/`auto-index`
targets are operator-supplied today), an agent-invented
`git:internal-host/repo` target becomes an outbound connection to an
arbitrary host — the exact class of problem the websearch SSRF guard was
built to prevent, but with no equivalent guard on the acquisition seam
(Annotation 5). Suggested fix: config allowlist of clone hosts
(`git_clone_hosts`) + explicit opt-in for `file:` targets.

### N-06 · P1 — C++ imports use a Python-shaped websearch lane and get no usage surface

Two compounding defects in the websearch lane for C++ packages:

1. `pipeline._websearch_stage` builds
   `query = f"{root} python library {' '.join(apis[:3])}"` (pipeline.py:493)
   — but the gate routes **C++** include roots (`<boost/asio.hpp>` →
   KNOWN-registry miss → EXTERNAL_UNRESOLVABLE) into the same lane, so a
   C++ package would be websearched as a "python library".
2. The C++ adapter emits `ModuleImports(python=…, cpp_system=…,
   cpp_local=…)` with **no `bindings`** (cpp_adapter.py:98 vs
   python_adapter.py:189), and `usage.py` derives the lane's API list
   exclusively from `bindings`. So every C++ root lands in the lane with
   `apis == []`, the query degenerates to `"<root> python library"`, and
   `max_unknown_apis`-based lane selection (light→websearch vs
   heavy→reindex) is effectively unusable for C++.

Verified by code-path inspection (gate ladder + usage join). Suggested
fix: carry `language` through the gate mapping (`python:<root>` /
`cpp:<root>` keys already prefix raw imports — use it) and emit
`bindings` from the C++ adapter (`ns=::ns` style), or gate the websearch
lane to Python-only until C++ bindings exist.

### N-07 · P2 — Config file read errors escape as raw parser exceptions

`_read_config_file` (config.py:364–380) catches nothing: a malformed YAML
file surfaces as `yaml.YAMLError`, a malformed TOML as
`tomllib.TOMLDecodeError`, an unreadable path as `OSError`, and a JSON
parse as `ValueError` — while every *semantic* config problem raises the
typed `ConfigError`. The CLI's error handling and the user-facing
message quality diverge on exactly the failure users hit most (typo in
the config file). Suggested fix: wrap the parse in try/except and re-raise
`ConfigError(f"{path}: {exc}")`.

### N-08 · P2 — `CLI._index_one` accepts but ignores its websearch parameters

`_index_one(target, config, store, tally, websearch_config=None,
web_searcher=None, fetch_url_fn=None)` (cli.py:74–117) forwards all
three into `IndexPipeline`, but at line 98 it calls
`generate_install_spec(_open_gateway(config), …)` — constructing a
**second** `LLMGateway` (with its own transport + rate limiter) per
indexed package, instead of reusing the caller's gateway. Under
`auto-index` (up to `auto_index_max_packages = 5` plus discovery rounds)
this multiplies rate-limiter state and can exceed the provider RPM limit
because limiters don't share state across instances. Same instance-churn
pattern for `service.websearch_services` per call. Suggested fix: thread
one gateway/searcher instance through `_run_auto_index` (the parameters
already exist — they are just unused for the gateway).

### N-09 · P2 — vec0 dimension mismatch raises raw OperationalError, not a boundary error

`upsert_symbol` writes the vector row inside the transaction
(sqlite_store.py:292–300). A wrong-length embedding aborts with
`sqlite3.OperationalError: Dimension mismatch for inserted vector for
the "embedding" column. Expected 768 dimensions but received 64`
(reproduced in the scratch harness). Because the store contract is
"KV-shaped seam, capabilities, typed errors", this is the one untyped
error path on the write side: the pipeline's `_EmbeddingError` handling
never sees it as an embedding problem, so an item lands as a generic
failure rather than an embed-deferred one (the transcript above shows the
transaction rollback leaves the KV/FTS rows unwritten — atomicity is
correct, the *classification* is not). Suggested fix: length-check
against `len(embedding) == self._dim` in `upsert_symbol` and raise a
typed error.

### N-10 · P2 — `chat_json`'s `schema_hint` parameter is dead code

`LLMGateway.chat_json(..., schema_hint=None)` appends the hint to the
instruction (gateway.py:198–201), but no caller in `src/` passes it
(grep confirms the only reference is the parameter itself). Either wire
it where validators already describe their shape (`_validate_*`
closures) or remove the parameter. Harmless today, but it implies a
capability that does not exist.

### N-11 · P2 — Deferred-ledger repair can loop without progress cap

`_summarize_stage`'s repair loop re-submits pending items for
`DEFERRED_RETRY_ROUNDS = 2` rounds (pipeline.py:101, 642), stopping when
a round makes no progress (`progressed == 0`, line 660). Progress is
measured as `calls > 0`, i.e. *any successful chat* — so an item whose
chat succeeds but whose **embed** deterministically fails (e.g. a
provider returning 200-but-invalid vectors) counts as progress every
round: the embed-only repair path only triggers when the ledger reason
is already `"embed"` and the summary is fresh, and a fresh
embed-failure re-marks the item each round without incrementing any
ceiling on `attempts`. Two consequences: (a) repair rounds always burn
their full budget on a deterministically-broken embed path, inflating
per-run cost; (b) the `attempts` field in the ledger is recorded
(pipeline.py:701) but never consulted as a circuit-breaker. Not a hang —
the round cap bounds it — but the retry budget is spent identically on a
failure that will never heal this run. Suggested fix: treat repeated
identical `last_error` as non-progress, or consult `attempts` before
re-submitting.

### N-12 · P3 — `logging_setup.py` and `tools/superproxy/…/logging_setup.py` are near-duplicates

Both implement the same `Formatter`, `_add_levels`, `_resolve_level`,
`setup_logging` (~6K chars each). The tool is vendored as a separate
project (own `pyproject.toml`, own `.style.yapf`) so this may be
deliberate, but a drift between the two formatters would produce
inconsistent logs in CI (both run in `.github/workflows/ci.yml`). If
duplication is intended, add a header comment in each stating the
synchronization policy; otherwise import the shared one.

### N-13 · P3 — `search_library` tool does not convert `ValueError` to a tool error

The two MCP wrappers have asymmetric error contracts:
`fetch_symbol_source_tool` converts both `LookupError` and `ValueError`
to `ToolError` (server.py:54–57), but `search_library_tool` converts
only `LookupError` (server.py:40–43). `SearchEngine.search` raises
`ValueError("Query must be a non-empty string")` (engine.py:133) for an
empty/whitespace query, so such a tool call surfaces as an unhandled
exception at the MCP boundary instead of a clean tool message — the
exact asymmetry `fetch_symbol_source_tool` already avoided. One-line fix:
`except (LookupError, ValueError)` in `search_library_tool`.

### N-14 · P3 — README documents `git:` URL forms the loader rejects

`README.md` advertises `git:<host>/<path>` and `github:org/repo` targets;
the loader additionally accepts `ssh`, `file`, and `http(s)` (matching
`_REMOTE_SCHEMES`) but **requires** well-formed host/path and rejects
anchor shapes it does not know (`Unexpected GitHub URL shape`,
source_loader.py:320–323). Not a defect — a documentation alignment
item: list the accepted schemes and shapes in README so operators don't
discover them by error message.

### N-15 · P3 — `.pytest_cache` and `.ruff_cache` present at repo root and in tools/

Both caches are artifacts of local runs present in the working tree
(`.pytest_cache/` at repo root and `tools/superproxy/.pytest_cache/`,
plus `.ruff_cache/`). The committed `.gitignore` is 64 bytes and covers
only `.chatty/`, `build/`, and `*.egg-info/` — it does **not** list any
cache directory, so these are one careless `git add .` away from being
tracked, and CI's pytest/ruff runs will keep recreating them. Suggested
fix: add `.pytest_cache/`, `.ruff_cache/`, `__pycache__/`, and
`*.pyc` to the repo-level `.gitignore` (covering `tools/` too).

---

*End of Review*