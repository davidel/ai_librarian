# Per-API Websearch with Global Cache + LLM Summarization

## Status

**Implemented** (pipeline change-set; see "Implementation order" for
what landed where). Originally a proposal reviewed against the code
(2025 review pass — see "Review findings" below). Agreed
implementation order with the maintainer:

1. **Change-set 1 (landed)**: this document, plus the usage-surface
   hygiene fix (phantom empty-string root from relative imports) with
   its regression test.
2. **Change-set 2 (this one)**: the pipeline change (per-API websearch
   + global cache) — everything in the Design section below, with the
   two revisions recorded inline (§3/§7 attribution scope; §4 record
   shape; Review-finding 3 C++ update per the maintainer's Fork A
   decision).

## Motivation

Today:
1. Websearch does **one search per import root/package** (e.g., `boost`), not per API.
2. The search result is a raw excerpt (~2000 chars) stored per-package.
3. During summarization, **every symbol** in **every package** calls the LLM to figure out what external APIs do, using the raw excerpt as context. The LLM re-derives API knowledge repeatedly.

Your proposal inverts this:
1. Websearch does **one search per API** (targeted query).
2. **LLM summarizes the fetched docs once** per unique external API.
3. Store that LLM-produced summary **globally** keyed by `root:api`.
4. Every symbol in every package reads the pre-summarized API description — no per-symbol LLM re-derivation.

**Cost impact:** One LLM call per unique external API globally, instead of one LLM call per symbol per package that uses it. For popular APIs (e.g., `sqlalchemy.orm.Session` used by 500 symbols across 50 packages), 1 LLM call instead of 500.

## Stage ordering

| Stage | Method | What happens | LLM call? |
|-------|--------|--------------|-----------|
| Stage 3 | `_websearch_stage()` | Search per API → fetch docs → **LLM summarizes the API docs once** → store globally (TTL) | **Yes** (one per unique API, globally) |
| Stage 4 | `_summarize_stage()` → `_process_item_inner()` | LLM summarizes internal symbols, reads pre-summarized external API descriptions from the global cache | **Yes** (one per symbol; external API context arrives pre-summarized) |

## Review findings (verified against the code)

These findings settle the original plan's open questions:

1. **`aggregate_usage` already tracks per-root APIs.** `apis` are qualified dotted paths (`pandas.read_csv`) from the `CallEdge` × `ModuleImports.bindings` join. *Open question 1 is closed — no new extraction is needed.*

2. **Python from-imported bare calls already attribute.** `qualified_api` resolves `call_kind == "plain"` via `bindings.get(callee_name)`: `from weirdmod import thing; thing()` yields `weirdmod.thing` (verified with a scratch run during review). *The premise that this case is broken was wrong; no attribution fix is needed for it.*

3. **C++ roots always have zero APIs — today and by design.** The C++ adapter emits no `bindings` (only `cpp_system`/`cpp_local` include lists), namespace calls carry qualification in `callee_name` (`ns::fn`, `call_kind="namespace"`) with no receiver, and `aggregate_usage` skips files without bindings. Mapping `ns::fn()` onto include root `eigen3` needs parser/clang-session work (include-path-segment joins or clang cursor resolution) — **out of scope here; separate future proposal**. Until then, the zero-API fallback path (Decision 1) preserves C++ coverage.
   **Update (implementation time):** overtaken by events — declared-home attribution (the BETTER_CALL_EDGES work) landed between the review pass and this implementation, and it attributes `ns::fn()` to the include's lane root with the declared path as the API string (`usage["cpp:apifoo"]["apis"] == ["Apfoo::greet"]`; see `test_cpp_declared_attribution.py`). Per the maintainer's decision on this change-set, C++ roots **go per-API when their usage surface carries APIs** (Fork A), and the zero-API fallback now serves only roots with no attributed APIs ("evidence-free roots") — any language.

4. **The web context block is not part of the summary freshness hash.** `_item_inputs` hashes member hashes + dep summaries + module context; `_web_context_for` output is not hashed. Switching from per-package excerpts to global per-API summaries therefore does **not** invalidate existing summaries — they refresh on their existing schedule.

5. **KV kind `"symbol"` is the correct home for the global cache.** `_KV_KINDS = ("symbol", "package", "filestamp")` is fixed in the sqlite backend; existing `pkg:*` side records already live there. `_gc_stage` only deletes records whose `package_id` matches the current package — global digests carry none, so they are **GC-safe**; `scan("symbol")` passes them through untouched.

6. **`RateLimiter` (`llm/gateway.py`) is directly reusable** for `WS_REQUESTS_PER_MINUTE` (None = unlimited; thread-safe slot reservation, `acquire()` under the lock).

7. **`chat_json(prompt, system=, validate=)` supports a validator hook** — a `{"summary": str}` validator fits the existing `_validate_*` payload style (summary / query-rewrite / rerank).

8. **Stats are additive-safe.** `run()` returns `websearch_calls` today; adding `websearch_cache_hits` / `websearch_summaries` does not break `test_cli.py`'s stats double (`"websearch_calls": 0`) or the tally.

9. **The `_websearch_lanes` map is root-keyed** (bare root for Python, `cpp:{root}` for C++), decided in the gate stage via `adapter.lane_key(raw_import)`. The per-API loop changes what happens *inside* the "websearch" lane only; lane-key semantics are untouched.

10. **The web context block is not part of the hash but its *content* changes shape** (per-root excerpt → per-API summaries). Because (4) holds, no invalidation logic is needed; the prompt grows/shrinks per package with the APIs the package actually uses.

## Decisions (agreed with the maintainer)

| Decision | Choice |
|---|---|
| Zero-API roots (all C++ roots today) | **Fallback, not skip**: today's root-level search + per-package digest (no LLM summary) until the C++ attribution work lands |
| Heavy roots (> `max_unknown_apis`) | **Plan-faithful**: top-N APIs websearched; the root-level "reindex" queueing disappears |
| Concurrency | **No lock** — the stage stays single-threaded (main thread); no double-check |
| LLM summary failure | **Don't persist**; re-search + re-summarize next run |
| Empty search results | **TTL-bearing not-found marker** in the global cache |
| Storage | **KV kind `"symbol"`**, keys `websearch:api:{root}:{api}` |
| TTL | **Enforced** — expired records are re-searched; the old key is deleted on refresh |
| Per-API query | `"{root} {LANGUAGE_NAME} {api} reference documentation"` inside the adapters' `search_query` |
| Python attribution | Already correct for from-imported bare calls; only the phantom-root hygiene fix is in scope |
| C++ parse attribution | Out of scope (separate future proposal) |

### Decision notes

- **Why the zero-API fallback matters:** skipping zero-API roots would strip unresolvable C++ includes of web documentation and break `test_cpp_unresolvable_lane_searches_cpp_language`, which asserts the root-level search fires with the language-correct query and a digest lands in `pkg:{id}:websearch_findings`. The fallback keeps that test green and C++ coverage unchanged until the C++ attribution proposal lands.
- **Why heavy roots lose the reindex queue:** per-API searching within budget is strictly cheaper than queueing a whole-library reindex, and the per-API digest is reusable globally. `max_unknown_apis` is reinterpreted as the per-root API budget.
- **Why no lock:** `_websearch_stage` runs on the main thread (the plan's own concurrency table confirms this), and `_summarize_stage` reads findings only after the websearch stage completed. A lock would be speculative dead code.
- **Why not-found markers:** without one, an API with genuinely no public docs re-searches every run. The marker is TTL-bearing so a retry happens after `WS_CACHE_TTL_S`.
- **Why don't-persist on LLM failure:** a failed summary next to a fresh excerpt would present a stale-looking summary as authoritative. Not persisting keeps "summary present" ⇔ "LLM verified" a true invariant, at the cost of one re-search on the next run.

## Design

### 1. Per-API loop inside the websearch lane

```python
for root, lane in self._websearch_lanes.items():
  if lane != "websearch":
    continue
  apis = self._usage.get(root, {}).get("apis", [])
  if not apis:
    # Zero-API fallback (evidence-free roots): today's root-level
    # search + per-package digest, no LLM summary — the excerpt
    # describes a root, not one API. C++ roots with attributed
    # APIs (declared-home attribution) go per-API like Python.
    <today's code path, unchanged>
    continue
  for api_name in apis[:max_apis]:
    digest = self._cached_api_digest(root, api_name)   # TTL-aware
    if digest is not None:
      self._websearch_findings[f"{root}|{api_name}"] = digest
      self.websearch_cache_hits += 1
      continue
    if not self._ensure_search_budget(root, api_name):
      continue           # budget exhausted: skip, no marker
    query = adapter.search_api_query(root, api_name)
    digest = self._search_fetch_summarize(root, api_name, query)
    if digest is None:
      continue    # LLM-failure (marker already persisted by callee)
    self._websearch_findings[f"{root}|{api_name}"] = digest
```

In-memory keys: per-API digests are held in `self._websearch_findings` under `"|"-joined` string keys (`f"{root}|{api_name}"`); zero-API fallback digests keep the bare `root` key. All keys stay strings because the findings dict is JSON-serialized into `run()` stats and into the per-package side record; `_web_context_for` renders whichever shape a key carries (a `|`-joined key renders per-API, a bare key renders root-level).

### 2. `_lane_for_root` simplifies; `max_unknown_apis` becomes the per-root API budget

`_lane_for_root` returns `"websearch"` for every unresolvable root (the "reindex" lane value disappears; the heavy-root warning goes away). `max_unknown_apis` is now the **per-root cap on how many APIs get websearched** (`apis[:max_apis]`).

Removed: the reindex-lane log line and its queueing semantics; `_lane_for_root`'s `max_unknown_apis` comparison moves into the loop cap.

### 3. Prompts (new)

```python
EXTERNAL_API_SUMMARY_SYSTEM = ("You summarize external API documentation for a code-search"
                               " index. STRICT raw JSON only. No markdown, no code fences.")

EXTERNAL_API_SUMMARY_PROMPT = """\
External API: `{api_name}` (from `{root}`)

Raw documentation excerpt:
{excerpt}

Return STRICT raw JSON with exactly this field:
{{
  "summary": "concise description of what this API does, <= 200 characters"
}}
"""
```

`api_name` is the qualified dotted path (`sqlalchemy.orm.Session`) so the model sees the full context; `root` is the lane key (`cpp:`-prefixed for C++, but per Decision table C++ never reaches the per-API path).

### 4. Global cache keys, record shape, TTL

```
websearch:api:{root}:{api_name}  ->  {
  "query":    "<per-API query>",
  "title":    "<top hit title>",
  "url":      "<top hit url>",
  "excerpt":  "<fetched excerpt, truncated to the fetch budget>",
  "summary":  "<LLM-produced summary>",
  "api_name": "<qualified dotted api>",
  "root":     "<lane key>",
  "ts":       "<epoch seconds at persist>",
}
```

An empty-results search persists instead a **not-found marker** with
the same key shape (empty `title`/`url`/`excerpt`/`summary`, real
`ts`) so an API with genuinely no public docs is not re-searched
until the TTL expires — the marker is an ordinary record of the shape
above (no separate `"not_found"` boolean), so the cache lookup, the
findings snapshot, and the context renderer treat one record shape
uniformly: a fresh marker is a hit that renders nothing.

Cache lookup (`_cached_api_digest`): `store.get("symbol", key)` → `None` ⇒ miss. Record present and `now - ts <= WS_CACHE_TTL_S` ⇒ hit (digest or marker — the caller renders `summary`-bearing records, drops empty ones). Expired ⇒ `store.delete("symbol", key)` then treat as a miss.

### 5. `_summarize_external_api`

```python
def _summarize_external_api(self, api_name, root, excerpt):
  """LLM summary of one external API's fetched docs; '' on failure."""
  try:
    raw = self._gateway.chat_json(
        system=prompts.EXTERNAL_API_SUMMARY_SYSTEM,
        prompt=prompts.EXTERNAL_API_SUMMARY_PROMPT.format(
            api_name=api_name, root=root, excerpt=excerpt or "(no docs found)"),
        validate=...,
    )
  except GatewayError as error:
    _LOG.warning("websearch lane: api summary failed for %s (%s): %s",
                 api_name, root, error)
    return ""
  return (raw.get("summary") or "").strip()
```

Empty summary ⇒ the digest is **not persisted** (Decision: don't persist on LLM failure); the caller moves on.

### 6. `_web_context_for` renders per-API summaries

The "Web research for unknown dependencies" block changes shape:

```
Web research for unknown dependencies:
- sqlalchemy.orm.Session (sqlalchemy python sqlalchemy.orm.Session reference documentation): io_context represents ...
- boost.asio.io_context (boost C++ boost.asio.io_context reference documentation): path represents ...
```

Each line: `- {api_name} ({title or 'no title'}): {summary or excerpt-or-fallback}`. Roots with zero-API fallback digests keep today's rendering (`- {root} ({title}): {excerpt or fallback}`).

The root-level filter (`members.intersection(self._usage[root]["symbols"])`) stays for fallback digests: a symbol only gets context for roots whose usage surface it belongs to. Per-API entries filter on **this run's** attribution: `usage[root]["api_symbols"][api]` ∩ the item's members — a symbol sees only the APIs it actually touches.

### 7. Per-API symbol attribution lives in `usage.py`, not in the record

~~Store the using symbol ids in the digest~~ **(revised during
implementation)**: the global record is shared across packages, so any
`symbols` field it carried would belong to whichever package cached it
first — a later package would hit the cache and then filter against
another package's symbol ids, and its context lines would never
render. The per-API attribution is therefore computed **per run** by
`aggregate_usage` (new `api_symbols: {api: [symbol_ids]}` field per
root) and consumed directly by `_web_context_for`. The cache record
stays attribution-free: `{query, title, url, excerpt, summary,
api_name, root, ts}`.

### 8. Config additions (`src/ai_librarian/config.py`)

```python
WS_MAX_SEARCHES_PER_PACKAGE = _env_int("WS_MAX_SEARCHES_PER_PACKAGE", 20)
WS_MAX_SEARCHES_PER_ROOT = _env_int("WS_MAX_SEARCHES_PER_ROOT", 5)
WS_CACHE_TTL_S = _env_int("WS_CACHE_TTL_S", 86400 * 30)
WS_REQUESTS_PER_MINUTE = _env_int("WS_REQUESTS_PER_MINUTE", None)
```

`WS_REQUESTS_PER_MINUTE` is opt-in (None = unlimited), matching the LLM rate limiter pattern.

New resolved `config.websearch` fields: `max_searches_per_package`, `max_searches_per_root`, `cache_ttl_s`, `requests_per_minute`. `_materialize_websearch` accepts the four new keys (unknown-key rejection set extended), with the usual `_as_int` validation (positive ints; `requests_per_minute` may be None; `cache_ttl_s` >= 0; 0 = never expire).

`WS_MAX_SEARCHES_PER_ROOT` caps `apis[:max_apis]` (min of `max_unknown_apis` and `max_searches_per_root`); `WS_MAX_SEARCHES_PER_PACKAGE` is the run-wide budget across roots.

### 9. Budgets and rate limiting

- `_search_budget`: the pipeline tracks `self._searches_this_run`; when it reaches `max_searches_per_package`, remaining APIs log a warning and are skipped (no marker persisted — budget exhaustion is not "not-found").
- `WS_REQUESTS_PER_MINUTE`: one `RateLimiter` instance built in `__init__` when configured; `acquire()` before each search. No lock needed (Decision: no lock; the limiter is internally thread-safe anyway).
- Cache hits consume neither the search budget nor rate-limiter slots.

### 10. Concurrency and thread safety

| Stage | Concurrency | Touches websearch cache? |
|-------|-------------|--------------------------|
| `_parse_stage` | `ParseWorkerPool` (multiprocessing, spawn) | **No** — parse only |
| `_gate_stage` | Main thread, single | No |
| `_websearch_stage` | Main thread, single | Writes the findings dict + store + **LLM calls** |
| `_summarize_stage` | `ThreadPoolExecutor` | Reads findings via `_web_context_for` (after the websearch stage completed) |

No new synchronization is introduced (Decision: no lock). The store's own `RLock` serializes concurrent KV writes if a future change makes searches concurrent; the findings dict stays main-thread-owned.

### 11. Tests (new / changed)

New tests (`tests/python/test_indexer_pipeline.py`, reusing `_RecordingSearcher` + a chat_json-cappable gateway double):

1. **Per-API search fires per API** — Python package importing an unresolvable root with 2 APIs ⇒ 2 queries, each `"{root} python {api} reference documentation"` shape; 2 store records under `websearch:api:{root}:{api}`.
2. **Global cache hit skips search + LLM** — seed the store with a fresh digest, re-run ⇒ zero searches, zero summary calls; `websearch_cache_hits` counts them.
3. **TTL expiry re-searches** — seed with `ts` older than `cache_ttl_s` ⇒ re-search fires, old key replaced (same key, new content), no duplicate keys.
4. **Not-found marker** — searcher returns `[]` ⇒ `{"not_found": true, "query":…}` persisted; next run ⇒ no search, no LLM call.
5. **LLM summary failure ⇒ nothing persisted** — gateway raises `GatewayError` ⇒ no store record; next run re-searches.
6. **Zero-API fallback keeps today's behavior** — a C++ package (zero APIs) ⇒ one root-level search, per-package digest under `pkg:{id}:websearch_findings`, no per-API records, no summary LLM call.
7. **Budget cap** — 3 APIs, `max_searches_per_package=2` ⇒ 2 searches; third API skipped with a warning; no marker.
8. **`_web_context_for` renders per-API summaries** — prompt context contains `- {api} ({title}): {summary}`; symbols not touching the API don't see it.
9. **Relative-import phantom root fix** — a package with `from .mod_a import helper; helper()` ⇒ no `""` root in `usage_surface`; absolute counterpart attributes to its root.
10. **Per-API symbol attribution** — `usage[root]["api_symbols"][api]` lists only symbols whose edges produced that API; `_web_context_for` uses it for per-API filtering.

Changed tests:

- `test_cpp_unresolvable_lane_searches_cpp_language` — keeps passing (zero-API fallback path).
- Any test asserting the heavy-root "reindex" warning/queueing — updated to the new lane semantics (top-N websearched, reindex gone).
- Stats assertions gain the new counters (additive).

## Files to touch

1. `docs/WEBSEARCH_PER_API_GLOBAL_CACHE.md` — this document
2. `src/ai_librarian/indexer/usage.py` — phantom-root hygiene fix (**this
   change-set**); per-API symbol attribution (next change-set)
3. `src/ai_librarian/indexer/pipeline.py` — per-API loop, `_cached_api_digest`, `_summarize_external_api`, `_web_context_for`, budgets/rate limiting, stats counters, `_lane_for_root` simplification (next change-set)
4. `src/ai_librarian/llm/prompts.py` — EXTERNAL_API_SUMMARY_SYSTEM / PROMPT
5. `src/ai_librarian/config.py` — four new WS_* knobs + `_materialize_websearch` extension
6. `src/ai_librarian/parsing/base.py` + `python_adapter.py` — per-API `search_query` wording (`{root} {LANGUAGE_NAME} {api} reference documentation`)
7. `config.example.yaml` + `README.md` — document the new knobs and the new lane semantics
8. `tests/python/test_indexer_pipeline.py`, `tests/python/test_config.py` — tests above

## Files to NOT touch

- `ASK_LLM_FOR_KNOWN.md` — separate proposal, set aside.
- Import gate classification logic (`_resolve`, `classify`) — unchanged.
- Symbol summarization prompt (`SUMMARY_SYSTEM` / `SUMMARY_PROMPT`) — unchanged; it just receives better external API context.
- `storage/sqlite_store.py` — no schema/KV-kind changes (Decision: reuse `"symbol"` kind).

## Degradation matrix (unchanged invariant: the lane never fails a run)

| Failure | Handling |
|---|---|
| No searcher configured (`policy=fallback`, no backends) | Root/API skipped with a warning; run proceeds |
| Search backend error / empty results | **Not-found marker** persisted (TTL); no LLM call |
| Fetch error / empty excerpt | Digest persisted with empty excerpt; the summarizer receives "(no docs found)" |
| LLM summary failure (`GatewayError` / empty summary) | **Nothing persisted**; next run re-searches + re-summarizes |
| Search budget exhausted | Remaining APIs skipped with a warning; no marker |
| Cache record expired | Old key deleted; re-search + re-summarize |

## Implementation order

1. **Change-set 1 (landed)** — this doc + the `usage.py` hygiene fix
   (phantom empty-string root from relative imports; small, pure,
   unit-testable) + its regression test.
2. **Change-set 2 (this one, implemented)** — the pipeline change:
   per-API loop, global cache, prompts, config knobs,
   `_web_context_for` rendering, budgets, per-API symbol attribution
   (`api_symbols` in `usage.py`), tests.

Each change-set is independently green (tests + ruff) and
independently committable.

## Open questions

1. ~~**Per-API symbol attribution depth**~~ **Resolved in
   change-set 2** — attribution lives in `usage.py`
   (`api_symbols` per root), computed fresh each run; the digest
   record carries no symbol ids (see §7).
2. ~~**C++ per-API symbols bridge**~~ **Resolved in change-set 2** —
   libclang declared-home attribution feeds `api_symbols` through the
   same `usage.py` join; C++ roots with attributed APIs go per-API
   (maintainer Fork A decision), evidence-free roots keep the
   root-level fallback.
3. **C++ chain-folding limitation (v1)** — clang folds external-to-external include chains: a declaration seen through a transitive header attributes to the direct include's root, or degrades to unknown when that direct include is not package-resolvable. Deep-header APIs never mis-attribute to a wrong root; they land in the unknown-root lane. Known v1 limitation; revisit if attribution misses show up in the e2e3 corpora.
4. **Cache pruning** — global records accumulate forever (GC-safe but unbounded). A later change could sweep `websearch:api:*` keys with an LRU or last-hit refresh. Not in this change-set.
