# Per-API Websearch with Global Cache + LLM Summarization

## Status

Proposal. Not implemented.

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

**Cost impact:** One LLM call per unique external API globally, instead of one LLM call per symbol per package that uses it. For popular APIs (e.g., `sqlalchemy.orm.Session`, `boost::asio::io_context`), this is an order-of-magnitude reduction in LLM summarization calls.

## Stage ordering

| Stage | Method | What happens | LLM call? |
|-------|--------|--------------|-----------|
| Stage 3 | `_websearch_stage()` | Search per API → fetch docs → **LLM summarizes the API docs once** → store globally | **Yes** (one per unique API) |
| Stage 4 | `_summarize_stage()` → `_process_item_inner()` | LLM summarizes internal symbols, reads pre-summarized external API descriptions from global cache | **Yes** (one per symbol, but external API context is pre-summarized) |

## What changes

### 1. Lane decision shifts from root to API (`src/ai_librarian/indexer/pipeline.py`)

Today: `_lane_for_root(root)` returns one lane for the whole root.

New: `_lane_for_api(root, api_name)` decides per API whether to websearch it.

```python
def _lane_for_api(self, root, api_name):
    usage = self._usage.get(root, {})
    apis = usage.get("apis", [])
    max_apis = self._websearch_config["max_unknown_apis"]
    if len(apis) > max_apis:
        if api_name not in apis[:max_apis]:
            return "reindex"
    return "websearch"
```

### 2. `_websearch_stage` searches per API and LLM-summarizes

Today:
```python
for root in self._websearch_lanes:
    query = adapter.search_query(root, apis)  # one query per root
    results = self._web_searcher.search(query, ...)
    # store raw excerpt per-package
```

New:
```python
for root in self._websearch_lanes:
    for api_name in apis_for_root:
        lane = self._lane_for_api(root, api_name)
        if lane != "websearch":
            continue
        # Check global cache first
        cache_key = (root, api_name)
        if cache_key in self._websearch_findings:
            continue  # already summarized globally
        # Search + fetch
        query = adapter.search_query(root, [api_name])
        results = self._web_searcher.search(query, max_results=5)
        top = results[0]
        url = top.get("url") or ""
        excerpt = self._fetch_url_fn(url)[:2000] if url else ""
        # LLM summarizes the raw docs once
        summary = self._summarize_external_api(root, api_name, excerpt)
        # Store globally
        digest = {
            "query": query,
            "title": top.get("title") or "",
            "url": url,
            "excerpt": excerpt,
            "summary": summary,  # LLM-produced summary of the API
            "api_name": api_name,
        }
        self._websearch_findings[cache_key] = digest
        self._store.set("symbol", f"websearch:api:{root}:{api_name}", digest)
```

### 3. New method: `_summarize_external_api`

LLM call that summarizes the raw websearch excerpt into a concise API description:

```python
def _summarize_external_api(self, root, api_name, excerpt):
    """Ask the LLM to summarize an external API's docs into a concise description."""
    raw = self._gateway.chat_json(
        system=prompts.EXTERNAL_API_SUMMARY_SYSTEM,
        prompt=prompts.EXTERNAL_API_SUMMARY_PROMPT.format(
            root=root,
            api_name=api_name,
            excerpt=excerpt or "(no docs found)",
        ),
    )
    return raw.get("summary", "")
```

New prompts in `src/ai_librarian/llm/prompts.py`:

```python
EXTERNAL_API_SUMMARY_SYSTEM = ("You summarize external API documentation for a code-search"
                               " index. STRICT raw JSON only. No markdown, no code fences.")

EXTERNAL_API_SUMMARY_PROMPT = """\
External API: `{root}.{api_name}`

Raw documentation excerpt:
{excerpt}

Return STRICT raw JSON with exactly this field:
{{
  "summary": "concise description of what this API does, <= 200 characters"
}}
"""
```

### 4. Global cache keyed by `api:{root}:{api_name}`

Today: findings stored per package:
```
pkg:{package_id}:websearch_findings  -> {root: {query, title, url, excerpt}}
```

New: findings stored globally:
```
websearch:api:{root}:{api_name} -> {query, title, url, excerpt, summary, api_name, ts}
```

The `summary` field is the LLM-produced description. Any package importing the same API reads this global summary — zero duplicate LLM calls for API knowledge.

### 5. `_web_context_for` injects pre-summarized API descriptions

Today: context block lists roots with raw excerpts.

New: context block lists individual APIs with their LLM-produced summaries:

```
Web research for unknown dependencies:
- boost::asio::io_context (Boost.Asio API reference): io_context represents an I/O context object that manages asynchronous operations.
- boost::filesystem::path (Boost.Filesystem API reference): path represents a filesystem path and provides portable pathname manipulation.
```

Symbol summarization reads these pre-summarized descriptions instead of having the LLM re-derive them from raw excerpts.

### 6. Config additions (`src/ai_librarian/config.py`)

```python
WS_MAX_SEARCHES_PER_PACKAGE = _env_int("WS_MAX_SEARCHES_PER_PACKAGE", 20)
WS_MAX_SEARCHES_PER_ROOT = _env_int("WS_MAX_SEARCHES_PER_ROOT", 5)
WS_CACHE_TTL_S = _env_int("WS_CACHE_TTL_S", 86400 * 30)
WS_REQUESTS_PER_MINUTE = _env_int("WS_REQUESTS_PER_MINUTE", None)
```

`WS_REQUESTS_PER_MINUTE` is opt-in (None = unlimited), matching the LLM rate limiter pattern.

### 7. Concurrency and thread safety

| Stage | Concurrency | Touches websearch cache? |
|-------|-------------|--------------------------|
| `_parse_stage` | `ParseWorkerPool` (multiprocessing, spawn) | **No** — parse only |
| `_gate_stage` | Main thread, single | No |
| `_websearch_stage` | Main thread, single | Writes `self._websearch_findings` dict + store + **LLM calls** |
| `_summarize_stage` | `ThreadPoolExecutor` | Reads `self._websearch_findings` via `_web_context_for()` |

**Already safe:**
- Parse workers are isolated; finish before websearch.
- Websearch stage is single-threaded main thread.
- Summarize threads only read the dict.
- SQLite store is cross-process safe (WAL mode + internal lock).

**Defensive pattern (thread-safe + rate-limited):**

```python
with self._websearch_lock:
    if cache_key in self._websearch_findings:
        return self._websearch_findings[cache_key]  # cache hit

# Outside lock: rate limit + I/O (search + fetch)
self._websearch_rate_limiter.acquire()
digest = self._search_and_fetch(root, api_name)

with self._websearch_lock:
    # Re-check: another thread may have populated it while we were rate-limiting
    if cache_key not in self._websearch_findings:
        self._websearch_findings[cache_key] = digest
        self._store.set("symbol", f"websearch:api:{root}:{api_name}", digest)
```

**Locking semantics:**
- `self._websearch_lock` (`threading.Lock`) protects the in-memory dict for check-then-act atomicity.
- Rate limit acquisition happens *outside* the lock (I/O shouldn't block other threads' cache reads).
- Double-checked locking: re-check under lock after I/O to avoid duplicate writes if two threads searched the same API concurrently.
- SQLite `store.set()` is already internally locked — no additional synchronization needed there.

**Rate limiter:**
- Reuse `RateLimiter` from `src/ai_librarian/llm/gateway.py` — it is already a **generic** rate limiter: takes `requests_per_minute`, `acquire()` blocks until slot available, thread-safe via `threading.Lock`, None means unlimited. No LLM-specific logic.
- Config key `WS_REQUESTS_PER_MINUTE` (None = unlimited, matching LLM pattern).
- One rate limiter instance per pipeline, shared across all websearch calls in that process.
- Same object can be reused for any other rate-limited subsystem (embedding, fetch, etc.) — just instantiate with its own RPM.

**Cross-process (multiprocessing) degradation:**
- Parse workers (multiprocessing spawn) don't touch websearch cache — no issue.
- If multiple indexer processes run simultaneously: SQLite store serializes writes (WAL mode), but in-memory dicts are per-process.
- Two processes might both search the same API (wasted call, no corruption) — acceptable degradation.

## Cost implications

| Call type | Frequency | Cost |
|-----------|-----------|------|
| **LLM: external API summary** | Once per unique API globally | Medium (one call) |
| **LLM: symbol summarization** | Once per symbol per run (freshness-aware) | Medium (one call) |
| **Websearch: search + fetch** | Once per unique API globally | Low |

**Before:** LLM re-derives what `sqlalchemy.orm.Session` does in every symbol of every package that imports it.
**After:** LLM summarizes `sqlalchemy.orm.Session` once globally; every symbol reads the pre-summarized version.

**Net LLM reduction:** For popular APIs used across many symbols/packages, this is an order-of-magnitude reduction in LLM summarization effort.

## Implementation order

### Step 1 — Global cache infrastructure
Change store key from `pkg:{package_id}:websearch_findings` to `websearch:api:{root}:{api_name}`. Load at init, skip if present, persist after fetch.

### Step 2 — External API summary prompt
Add `EXTERNAL_API_SUMMARY_SYSTEM` / `EXTERNAL_API_SUMMARY_PROMPT` to `src/ai_librarian/llm/prompts.py`.

### Step 3 — `_summarize_external_api` method
Add method to pipeline that calls LLM on raw websearch excerpt and returns summary.

### Step 4 — Per-API lane and loop
Change `_lane_for_root` to `_lane_for_api`. Change `_websearch_stage` to iterate over individual APIs, LLM-summarize, store globally.

### Step 5 — `_web_context_for` per-API output
Update context block to list individual APIs with LLM summaries instead of roots with raw excerpts.

### Step 6 — Search budget + TTL
Add config keys. Enforce caps. Store timestamp, skip expired on load.

### Step 7 — Tests
Test that:
- Same API imported by two packages is searched + LLM-summarized only once globally.
- Per-API query includes the API name.
- Cache hit skips both search and LLM call.
- Budget cap falls back to reindex/skip.

## Files to touch

1. `src/ai_librarian/llm/prompts.py` — EXTERNAL_API_SUMMARY_SYSTEM / PROMPT
2. `src/ai_librarian/indexer/pipeline.py` — lane logic, websearch stage, `_summarize_external_api`, cache keys, `_web_context_for`
3. `src/ai_librarian/config.py` — new config keys
4. `tests/python/test_indexer_pipeline.py` — new tests
5. `docs/WEBSEARCH_PER_API_GLOBAL_CACHE.md` — this document

## Open questions

1. **API extraction:** Where does `apis` come from per root? From `aggregate_usage` — verify it tracks individual API names per root.
2. **Root with no APIs:** Bare module imports with no specific API calls — skip websearch (nothing to summarize).
3. **Empty search results:** If search returns nothing, store a "not found" marker so we don't re-search every run.
4. **LLM failure on API summary:** Degrade gracefully — store raw excerpt as fallback, or mark API as unresolved.

## Files to NOT touch

- `ASK_LLM_FOR_KNOWN.md` — separate proposal, set aside for now.
- Import gate classification logic — unchanged.
- Symbol summarization prompt (SUMMARY_SYSTEM / SUMMARY_PROMPT) — unchanged, just receives better external API context.
