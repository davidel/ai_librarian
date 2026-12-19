# CODE_REVIEW.md — Detailed Implementation Trace

**Project:** `ai_librarian`
**Status:** Review only — no code changes committed yet.
**Owner:** Developer taking charge of implementation.
**How to use:** Each section below is a self-contained task. It lists the files to touch, the exact code to find, the replacement code to write, and the verification steps. Follow the steps in order; do not skip verification.

---

## 0. Ground Rules (Apply to Every Section)

| Rule | Requirement |
|------|-------------|
| Python formatting | Use `yapf` with `.style.yapf` (2-space indent). Run `format_file` on every file you touch. |
| Lint | Run `ruff` after every change. Do **not** add `# ruff: noqa` or `# noqa` comments without asking. |
| Dataclasses | **Not allowed** in this project. Use plain classes with `__init__` and properties if needed. |
| Tests | Do **not** poke at `_`-prefixed internals. Test public APIs only. |
| Commits | Do **not** commit until the reviewer approves the diff. |
| Backups | Every `write_file`/`patch_file` creates a timestamped backup automatically. |
| Commit message | No `"Co-Authored-By:"` comments. |

---

## 1. RateLimiter Holds Lock During `time.sleep()`

### Problem
`src/ai_librarian/llm/gateway.py`, class `RateLimiter`, method `acquire()`:

```python
def acquire(self):
  if self._min_interval <= 0.0:
    return
  with self._lock:
    while True:
      now = time.monotonic()
      wait_for = self._next_slot - now
      if wait_for <= 0.0:
        self._next_slot = max(now, self._next_slot) + self._min_interval
        return
      time.sleep(wait_for)  # BUG: sleep under lock serializes all threads
```

The docstring itself admits this: "the sleep happens under the lock — waiters cannot wake simultaneously." This means all threads block while one thread sleeps, collapsing throughput to effectively `min_interval * N_threads` instead of `min_interval`.

### Files to Touch
- `src/ai_librarian/llm/gateway.py`

### Implementation Trace

**Step 1.1** — Locate the `RateLimiter` class and its `acquire()` method.

Search for:
```
class RateLimiter:
```
in `gateway.py`. The `acquire()` method is directly below `__init__`.

**Step 1.2** — Replace the body of `acquire()` so the lock is released before sleeping.

Use `patch_file` with this exact SEARCH/REPLACE block:

```
<<<<<<< SEARCH
  def acquire(self):
    """Acquire the next slot, sleeping under the lock if needed.

    `requests_per_minute=None` (or <= 0) means unlimited: `acquire()`
    never sleeps. Otherwise each call is assigned the next 60/rpm slot
    reservation, so the average rate is honored even with bursts, and
    the sleep happens under the lock — waiters cannot wake simultaneously
    and hammer the endpoint together.
    """
    if self._min_interval <= 0.0:
      return
    with self._lock:
      while True:
        now = time.monotonic()
        wait_for = self._next_slot - now
        if wait_for <= 0.0:
          self._next_slot = max(now, self._next_slot) + self._min_interval
          return
        time.sleep(wait_for)
=======
  def acquire(self):
    """Acquire the next slot, sleeping outside the lock.

    `requests_per_minute=None` (or <= 0) means unlimited: `acquire()`
    never sleeps. Otherwise each call is assigned the next 60/rpm slot
    reservation, so the average rate is honored even with bursts, and
    the sleep happens outside the lock so other threads can contend
    for the next slot while one thread waits.
    """
    if self._min_interval <= 0.0:
      return
    with self._lock:
      now = time.monotonic()
      wait_for = self._next_slot - now
      if wait_for <= 0.0:
        self._next_slot = max(now, self._next_slot) + self._min_interval
        return
      # Capture the slot we intend to take, then release the lock
      # before sleeping so other threads can proceed.
      target_slot = self._next_slot
    time.sleep(wait_for)
    # Re-contend: another thread may have taken our slot while we slept.
    # Loop back to recompute against the current _next_slot.
    self.acquire()
=======
```

**Wait — recursion is risky.** A cleaner non-recursive approach uses a `threading.Condition` or a simple spin-retry outside the lock. Use this instead:

```
<<<<<<< SEARCH
  def acquire(self):
    """Acquire the next slot, sleeping under the lock if needed.

    `requests_per_minute=None` (or <= 0) means unlimited: `acquire()`
    never sleeps. Otherwise each call is assigned the next 60/rpm slot
    reservation, so the average rate is honored even with bursts, and
    the sleep happens under the lock — waiters cannot wake simultaneously
    and hammer the endpoint together.
    """
    if self._min_interval <= 0.0:
      return
    with self._lock:
      while True:
        now = time.monotonic()
        wait_for = self._next_slot - now
        if wait_for <= 0.0:
          self._next_slot = max(now, self._next_slot) + self._min_interval
          return
        time.sleep(wait_for)
=======
  def acquire(self):
    """Acquire the next slot, sleeping outside the lock.

    `requests_per_minute=None` (or <= 0) means unlimited: `acquire()`
    never sleeps. Otherwise each call is assigned the next 60/rpm slot
    reservation, so the average rate is honored even with bursts, and
    the sleep happens outside the lock so other threads can contend
    for the next slot while one thread waits.
    """
    if self._min_interval <= 0.0:
      return
    while True:
      with self._lock:
        now = time.monotonic()
        wait_for = self._next_slot - now
        if wait_for <= 0.0:
          self._next_slot = max(now, self._next_slot) + self._min_interval
          return
        target_slot = self._next_slot
      time.sleep(max(wait_for, 0.001))
      # Loop: recompute against the current _next_slot. Another thread
      # may have taken our slot while we slept, so we re-contend.
>>>>>>> REPLACE
```

**Step 1.3** — Verify imports.

Check that `time` is imported at the top of `gateway.py`. Search for:
```
import time
```
If missing, add it.

**Step 1.4** — Format and lint.

```bash
format_file --path src/ai_librarian/llm/gateway.py --formatter yapf --config_path .style.yapf
ruff check src/ai_librarian/llm/gateway.py
```

**Step 1.5** — Verification test (do not commit).

Write a temporary test in `.chatty/scratch/` that spawns 10 threads, each calling `acquire()` on a `RateLimiter(requests_per_minute=600)` (100ms interval), and asserts that the total elapsed time is approximately `10 * 0.1 = 1.0s`, not `10 * 0.1 * 10 = 10s`. Delete the scratch file after verification.

---

## 2. IndexStore KV Seam Is Leaky — Redesign Around Capabilities

### Problem
`src/ai_librarian/storage/base.py` declares `IndexStore` as a pure KV store:
> "consumers pass opaque keys and JSON blobs; no lookup mechanisms or schema details are exposed"

But `src/ai_librarian/storage/sqlite_store.py` and `src/ai_librarian/storage/postgres_store.py` expose FTS5 (`symbols_fts`), vector (`symbols_vec`), and relational tables directly. Meanwhile `src/ai_librarian/query/engine.py` performs hybrid recall (FTS5 + vec0 + RRF) by calling store methods that reach into these tables. The abstraction is fiction — you cannot swap in a pure KV backend.

### Files to Touch
- `src/ai_librarian/storage/base.py`
- `src/ai_librarian/storage/sqlite_store.py`
- `src/ai_librarian/storage/postgres_store.py`
- `src/ai_librarian/query/engine.py`

### Implementation Trace

**Step 2.1** — Read `base.py` in full to understand the existing capability constants.

Locate:
```python
__all__ = [
    "CAP_ATOMIC_MULTI_KEY",
    "CAP_EVENTUAL_SEAR...
```
Note all `CAP_*` constants and their docstrings.

**Step 2.2** — Add two new capability constants to `base.py`.

After the existing `CAP_*` constants (find the block ending with `CAP_ATOMIC_MULTI_KEY`), add:

```
<<<<<<< SEARCH
    "CAP_ATOMIC_MULTI_KEY",
=======
    "CAP_ATOMIC_MULTI_KEY",
    "CAP_TEXT_SEARCH",
    "CAP_VECTOR_SEARCH",
>>>>>>> REPLACE
```

**Step 2.3** — Add abstract stub methods for text and vector search to `IndexStore`.

Find the end of the public method declarations (after `def upsert_package`, before `def close`). Add:

```
<<<<<<< SEARCH
  def upsert_package(self, package):
    """Upsert a package record."""
    raise NotImplementedError

  def close(self):
=======
  def upsert_package(self, package):
    """Upsert a package record."""
    raise NotImplementedError

  def search_text(self, query, language, limit=10):
    """Full-text search over symbols.

    Returns a list of (symbol_id, score) tuples. Requires
    CAP_TEXT_SEARCH; raises UnsupportedCapabilityError otherwise.
    """
    _require_capability(self, CAP_TEXT_SEARCH)
    return self._search_text(query, language, limit)

  def search_vector(self, embedding, language, limit=10):
    """Vector similarity search over symbol embeddings.

    Returns a list of (symbol_id, score) tuples. Requires
    CAP_VECTOR_SEARCH; raises UnsupportedCapabilityError otherwise.
    """
    _require_capability(self, CAP_VECTOR_SEARCH)
    return self._search_vector(embedding, language, limit)

  def close(self):
>>>>>>> REPLACE
```

**Step 2.4** — In `sqlite_store.py`, declare capabilities and implement `_search_text` / `_search_vector`.

Find the `SQLiteIndexStore` class declaration. After its `__init__`, add a class attribute:

```
<<<<<<< SEARCH
class SQLiteIndexStore(IndexStore):
=======
class SQLiteIndexStore(IndexStore):
  CAPABILITIES = frozenset({
      CAP_ATOMIC_MULTI_KEY,
      CAP_TEXT_SEARCH,
      CAP_VECTOR_SEARCH,
  })
>>>>>>> REPLACE
```

Then find the `upsert_symbol` method. After it (or at the end of the class, before `close`), add:

```
<<<<<<< SEARCH
  def close(self):
=======
  def _search_text(self, query, language, limit=10):
    """FTS5-backed lexical search."""
    with self._conn_lock:
      rows = self._conn.execute(
          "SELECT symbol_id, bm25(symbols_fts) AS score "
          "FROM symbols_fts "
          "WHERE symbols_fts MATCH ? "
          "ORDER BY score "
          "LIMIT ?",
          (query, limit),
      ).fetchall()
    return [(row[0], float(row[1])) for row in rows]

  def _search_vector(self, embedding, language, limit=10):
    """vec0-backed vector similarity search."""
    dim = len(embedding)
    with self._conn_lock:
      rows = self._conn.execute(
          "SELECT symbol_id, distance "
          "FROM symbols_vec "
          "WHERE embedding MATCH ? "
          "ORDER BY distance "
          "LIMIT ?",
          (serialize_f32(embedding), limit),
      ).fetchall()
    return [(row[0], float(row[1])) for row in rows]

  def close(self):
>>>>>>> REPLACE
```

Note: You will need a `serialize_f32` helper. Check if one exists in `sqlite_store.py`; if not, add a small module-level function:

```python
import struct

def serialize_f32(values):
  return struct.pack(f"<{len(values)}f", *values)
```

**Step 2.5** — In `postgres_store.py`, mirror the same changes.

Add `CAP_TEXT_SEARCH` and `CAP_VECTOR_SEARCH` to its `CAPABILITIES` frozenset. Implement `_search_text` using `tsvector`/`plainto_tsquery`, and `_search_vector` using `pgvector` `<->` operator. Follow the same pattern as SQLite.

**Step 2.6** — Update `query/engine.py` to depend on the capability interface, not SQL table names.

Find where `SearchEngine` calls FTS5/vector search. It likely calls store methods like `self._store.search_text(...)` or reaches into `symbols_fts`. Replace any direct SQL table references with calls to `store.search_text()` and `store.search_vector()`, guarded by capability checks:

```python
if CAP_TEXT_SEARCH not in store.CAPABILITIES:
  # degrade gracefully: skip lexical recall
```

**Step 2.7** — Format and lint all four files.

```bash
format_file --path src/ai_librarian/storage/base.py --formatter yapf --config_path .style.yapf
format_file --path src/ai_librarian/storage/sqlite_store.py --formatter yapf --config_path .style.yapf
format_file --path src/ai_librarian/storage/postgres_store.py --formatter yapf --config_path .style.yapf
format_file --path src/ai_librarian/query/engine.py --formatter yapf --config_path .style.yapf
ruff check src/ai_librarian/storage/base.py src/ai_librarian/storage/sqlite_store.py src/ai_librarian/storage/postgres_store.py src/ai_librarian/query/engine.py
```

**Step 2.8** — Verification.

Run the existing storage tests:
```bash
python -m pytest tests/python/test_storage_sqlite.py tests/python/test_storage_postgres_dispatch.py -x -q
```
All must pass. Then write a scratch test that instantiates a minimal backend with `CAPABILITIES = frozenset()` and asserts `search_text()` raises `UnsupportedCapabilityError`.

---

## 3. Record Copy Pattern Uses Fragile `vars()` / `type(...)(**{...})`

### Problem
`src/ai_librarian/cli.py`, function `_replace_install_spec`:

```python
def _replace_install_spec(package, install_spec):
  """PackageRecord with the generated InstallSpec attached."""
  return type(package)(**{
      **vars(package),
      "install_spec": install_spec,
  })
```

This pattern:
1. Bypasses `__init__` validation (dumps `__dict__` directly).
2. Silently drops fields if a subclass adds `__slots__` or properties.
3. Scatters copy logic across callers instead of centralizing in the record class.
4. Performs no field-level validation on the copy.

The `_Record` base class in `models.py` mentions "validated copy" in its docstring, but this pattern does not use it.

### Files to Touch
- `src/ai_librarian/models.py` — add `with_changes()` to `_Record`
- `src/ai_librarian/cli.py` — replace `_replace_install_spec` body
- Search for other `type(...)(**{**vars(...)` patterns across the codebase and replace them too.

### Implementation Trace

**Step 3.1** — Locate `_Record` class in `models.py`.

Search for:
```
class _Record:
```
Read its full body. Note `__eq__`, `to_dict`, `from_dict`, and any existing copy helpers.

**Step 3.2** — Add `with_changes()` method to `_Record`.

Find the end of `__init__` or the last public method before `__eq__`. Insert:

```
<<<<<<< SEARCH
  def __eq__(self, other):
=======
  def with_changes(self, **kwargs):
    """Return a validated copy of this record with fields overridden.

    Args:
      **kwargs: Field names and new values. Any field not in kwargs
        keeps its current value.

    Returns:
      A new instance of the same class with the overridden fields,
      re-validated through __init__.

    Raises:
      TypeError: If any kwarg is not a valid field of this record.
      ValueError: If the resulting record fails __init__ validation.
    """
    # Collect current field values from __init__ parameters, not __dict__,
    # so subclasses with __slots__ or properties are handled correctly.
    import inspect
    sig = inspect.signature(self.__class__.__init__)
    field_names = [p.name for p in sig.parameters.values()
                   if p.name not in ("self",)]
    data = {}
    for name in field_names:
      data[name] = getattr(self, name)
    data.update(kwargs)
    # Validate unknown keys early.
    unknown = set(kwargs) - set(field_names)
    if unknown:
      raise TypeError(
          f"{self.__class__.__name__}.with_changes() got unexpected "
          f"keyword argument(s): {sorted(unknown)}")
    return self.__class__(**data)

  def __eq__(self, other):
>>>>>>> REPLACE
```

**Step 3.3** — Replace `_replace_install_spec` in `cli.py`.

```
<<<<<<< SEARCH
def _replace_install_spec(package, install_spec):
  """PackageRecord with the generated InstallSpec attached."""
  return type(package)(**{
      **vars(package),
      "install_spec": install_spec,
  })
=======
def _replace_install_spec(package, install_spec):
  """PackageRecord with the generated InstallSpec attached."""
  return package.with_changes(install_spec=install_spec)
>>>>>>> REPLACE
```

**Step 3.4** — Find and replace all other `vars()` copy patterns.

Search the codebase for:
```
vars\(
```
and
```
type\(.*\)\(
```
in `src/` (not tests). For each occurrence outside `models.py`, replace with `.with_changes(...)` using the appropriate field overrides.

**Step 3.5** — Format and lint.

```bash
format_file --path src/ai_librarian/models.py --formatter yapf --config_path .style.yapf
format_file --path src/ai_librarian/cli.py --formatter yapf --config_path .style.yapf
ruff check src/ai_librarian/models.py src/ai_librarian/cli.py
```

**Step 3.6** — Verification.

Write a scratch test in `.chatty/scratch/` that:
1. Creates a `PackageRecord` instance.
2. Calls `with_changes(install_spec=...)`.
3. Asserts the original is unchanged.
4. Asserts the copy has the new field and all other fields preserved.
5. Asserts `with_changes(bogus_field=...)` raises `TypeError`.

---

## 4. Inconsistent Error Handling Policy

### Problem
Multiple failure policies coexist without documentation:

| Location | Policy |
|----------|--------|
| `cli.py:_index_one` | Every failure logged + tallied, returns `None`, never raises |
| `query/engine.py` | LLM failures are warnings, not raised — search must return results |
| `parse_stage.py` | Per-file errors logged and skipped |
| `llm/gateway.py` | Transport errors retry with backoff, then rotate stack |
| `sqlite_store.py` | Some operations raise `UnsupportedCapabilityError` |

Inside `cli.py:_index_one`, a broad `except Exception` catches everything. `_build_pipeline` can re-raise `BaseException` after cleanup. Callers cannot predict whether an error propagates or is swallowed.

### Files to Touch
- `src/ai_librarian/cli.py` — primary
- `src/ai_librarian/indexer/pipeline.py` — secondary
- `src/ai_librarian/indexer/errors.py` — define error taxonomy

### Implementation Trace

**Step 4.1** — Read `cli.py:_index_one` in full.

Search for:
```
def _index_one(
```
Read the entire function, noting every `except` block, every `tally.record()` call, and every `return None` vs `raise`.

**Step 4.2** — Define an error taxonomy in `errors.py` (or create it if it doesn't exist in the indexer package).

Add to `src/ai_librarian/indexer/errors.py`:

```python
class IndexingError(RuntimeError):
  """Base class for all indexing errors."""


class SourceLoadError(IndexingError):
  """The source could not be loaded (clone failed, path missing, etc.)."""


class MissingDependenciesError(IndexingError):
  """Required dependencies are unavailable; indexing can continue degraded."""


class ParseSkipError(IndexingError):
  """An individual file failed to parse; skip it and continue."""


class FatalPipelineError(IndexingError):
  """Unrecoverable pipeline failure; abort the run."""
```

**Step 4.3** — Rewrite `_index_one` to use explicit error categories.

Replace the broad `except Exception` with specific handlers:

```
<<<<<<< SEARCH
  except SourceLoadError as error:
    tally.record("source-load", f"{target}: {error}")
    return None
  except MissingDependenciesError as error:
    if not defer_missing:
      tally.record("missing-dependencies", str(error))
    else:
      ...
    return None
  except Exception as error:
    tally.record("index-failure", f"{target}: {error}")
    return None
=======
  except SourceLoadError as error:
    tally.record("source-load", f"{target}: {error}")
    return None
  except MissingDependenciesError as error:
    if not defer_missing:
      tally.record("missing-dependencies", str(error))
    else:
      tally.record("missing-deferred", str(error))
    return None
  except ParseSkipError as error:
    tally.record("parse-skip", f"{target}: {error}")
    return None
  except FatalPipelineError:
    raise  # propagate to caller
  except IndexingError as error:
    tally.record("indexing-error", f"{target}: {error}")
    return None
>>>>>>> REPLACE
```

**Step 4.4** — Audit `pipeline.py` for re-raises.

Search for:
```
raise
```
in `pipeline.py`. Ensure only `FatalPipelineError` or `BaseException` (for cleanup) propagates; all domain errors are caught and tallied.

**Step 4.5** — Format and lint.

```bash
format_file --path src/ai_librarian/cli.py --formatter yapf --config_path .style.yapf
format_file --path src/ai_librarian/indexer/pipeline.py --formatter yapf --config_path .style.yapf
format_file --path src/ai_librarian/indexer/errors.py --formatter yapf --config_path .style.yapf
ruff check src/ai_librarian/cli.py src/ai_librarian/indexer/pipeline.py src/ai_librarian/indexer/errors.py
```

**Step 4.6** — Verification.

Run the CLI tests:
```bash
python -m pytest tests/python/test_cli.py -x -q
```
All must pass.

---

## 5. IndexPipeline Mixes Orchestration, Business Logic, and Persistence

### Problem
`src/ai_librarian/indexer/pipeline.py` (~13K lines) is a god class that:
- Owns stage sequencing (parse → gate → summarize → persist)
- Manages parse worker pools and clang sessions
- Handles deferred ledger repair rounds
- Coordinates websearch calls
- Persists to the store

Each stage (`ParseStage`, `GateStage`, `WebSearchStage`, `SummarizeStage`, `PersistStage`, `GraphStage`) is a separate class, but `IndexPipeline` still wires them together with significant logic inline. This makes individual stages untestable and the pipeline hard to extend.

### Files to Touch
- `src/ai_librarian/indexer/pipeline.py` — extract orchestrator
- Create new file: `src/ai_librarian/indexer/orchestrator.py`
- Each stage file (`parse_stage.py`, `gate_stage.py`, `websearch_stage.py`, `graph_stage.py`, `summarize.py`, `persist.py`) — verify stage interface

### Implementation Trace

**Step 5.1** — Define a `Stage` protocol.

In `orchestrator.py`, define:

```python
from typing import Protocol, runtime_checkable

@runtime_checkable
class Stage(Protocol):
  """A single pipeline stage.

    Stages are stateless: they receive a context object, perform their
    work, and return an updated context. They do not own orchestration
    concerns (retries, error policy, ordering).
  """

  def run(self, context: "PipelineContext") -> "PipelineContext":
    """Execute this stage, returning an updated context."""
    ...
```

**Step 5.2** — Define `PipelineContext`.

In the same file:

```python
class PipelineContext:
  """Mutable bag of intermediate results passed between stages."""

  def __init__(self, package, store, graph=None, parse_results=None,
               gate_data=None, websearch_data=None, summaries=None,
               stats=None):
    self.package = package
    self.store = store
    self.graph = graph
    self.parse_results = parse_results or {}
    self.gate_data = gate_data
    self.websearch_data = websearch_data
    self.summaries = summaries or {}
    self.stats = stats or {}
```

**Step 5.3** — Define `PipelineOrchestrator`.

```python
class PipelineOrchestrator:
  """Runs a list of stages in order, handling errors and lifecycle."""

  def __init__(self, stages: list[Stage]):
    self._stages = list(stages)

  def run(self, context: PipelineContext) -> PipelineContext:
    for stage in self._stages:
      context = stage.run(context)
    return context
```

**Step 5.4** — Extract stage classes to depend only on `PipelineContext`.

For each existing stage (`ParseStage`, `GateStage`, etc.), verify its `run()` method signature accepts the inputs it needs and returns what the next stage needs. If a stage currently reads from `self._package` or `self._store` directly, change it to read from `context.package` / `context.store`.

**Step 5.5** — Rewrite `IndexPipeline` to use the orchestrator.

Replace `_build_stages()` and the run loop with:

```python
def _build_stages(self, store):
  stages = [
      ParseStage(self._package, store, ...),
      GateStage(store, self._package, ...),
      WebSearchStage(...),
      GraphStage(...),
      SummarizeStage(...),
      PersistStage(store, ...),
  ]
  return stages

def run(self):
  context = PipelineContext(package=self._package, store=self._store)
  orchestrator = PipelineOrchestrator(self._build_stages(self._store))
  return orchestrator.run(context)
```

**Step 5.6** — Format and lint.

```bash
format_file --path src/ai_librarian/indexer/pipeline.py --formatter yapf --config_path .style.yapf
format_file --path src/ai_librarian/indexer/orchestrator.py --formatter yapf --config_path .style.yapf
ruff check src/ai_librarian/indexer/pipeline.py src/ai_librarian/indexer/orchestrator.py
```

**Step 5.7** — Verification.

Run the pipeline tests:
```bash
python -m pytest tests/python/test_pipeline_stages.py -x -q
```
All must pass.

---

## 6. SummarizeStage Mutable Shared State Without Synchronization

### Problem
`src/ai_librarian/indexer/summarize.py`, `SummarizeStage` maintains mutable instance state:

```python
self.summaries = {}       # line ~197: symbol_id -> summary produced this run
self.item_reverse_deps = {}  # line ~199: member_id -> consuming item ids
```

These are populated during `run()` and used across deferred repair rounds. If the pipeline runs multiple packages concurrently, this shared mutable state will race.

### Files to Touch
- `src/ai_librarian/indexer/summarize.py`

### Implementation Trace

**Step 6.1** — Read `SummarizeStage.__init__` and `run()`.

Search for:
```
class SummarizeStage:
```
Read `__init__` (note `self.summaries`, `self.item_reverse_deps`, `self._deferred`). Read `run()` (note how `state.item_reverse_deps` is assigned at line 257).

**Step 6.2** — Convert instance state to a `SummarizeContext` passed explicitly.

Replace:
```python
self.summaries = {}
self.item_reverse_deps = {}
```
with:
```python
# Stateless: summaries and reverse deps live in the per-run context.
```

**Step 6.3** — Thread `context` through all methods that use `self.summaries` or `self.item_reverse_deps`.

Find every method that reads or writes `self.summaries` or `self.item_reverse_deps`. Add a `context` parameter (a simple dict or a small `_SummarizeContext` class) and replace `self.summaries[...]` with `context.summaries[...]`, etc.

**Step 6.4** — Make `run()` create the context locally and pass it down.

```python
def run(self, parse_results, graph, file_texts, usage, websearch_lanes, websearch_findings):
  context = _SummarizeContext(graph, parse_results, file_texts, usage,
                              websearch_lanes, websearch_findings)
  ...
  state.item_reverse_deps = self._build_reverse_deps(items, graph, context)
  ...
```

**Step 6.5** — Format and lint.

```bash
format_file --path src/ai_librarian/indexer/summarize.py --formatter yapf --config_path .style.yapf
ruff check src/ai_librarian/indexer/summarize.py
```

**Step 6.6** — Verification.

Run the summarize tests:
```bash
python -m pytest tests/python/ -k summarize -x -q
```
All must pass.

---

## 7. Tests Coupled to Private `_`-Prefixed Internals

### Problem
Test files import and test private classes/functions:

- `tests/python/test_parse_pool.py` tests `_PoolWorker` (private class)
- `tests/python/test_parse_isolation.py` tests `_run`, `_serve`, `_package`, `_gateway` (all private)

This violates the project rule: "Tests should be written without poking at modules internal interface (the ones _ prefixed)."

### Files to Touch
- `tests/python/test_parse_pool.py`
- `tests/python/test_parse_isolation.py`
- Any other test file importing `_`-prefixed symbols

### Implementation Trace

**Step 7.1** — Find all test imports of private symbols.

Search in `tests/python/` for:
```
from ai_librarian.* import _*
```
and
```
import ai_librarian.* as *
```
followed by usage of `_` names.

**Step 7.2** — For each private symbol used in a test, identify the public API that exercises the same behavior.

Example: If `test_parse_pool.py` tests `_PoolWorker.lease()` and `_PoolWorker.release()` directly, rewrite the test to use `ParseWorkerPool` (the public class) and verify behavior through `lease()` / `release()` on the public pool.

**Step 7.3** — Rewrite tests to use public APIs only.

For each test:
1. Remove imports of `_`-prefixed names.
2. Replace with imports of public classes (`ParseWorkerPool`, `IndexStore`, `LLMGateway`, etc.).
3. Use fakes/doubles for collaborators (e.g., a fake transport for `LLMGateway`) instead of patching internals.

**Step 7.4** — Format and lint test files.

```bash
format_file --path tests/python/test_parse_pool.py --formatter yapf --config_path .style.yapf
format_file --path tests/python/test_parse_isolation.py --formatter yapf --config_path .style.yapf
ruff check tests/python/test_parse_pool.py tests/python/test_parse_isolation.py
```

**Step 7.5** — Verification.

```bash
python -m pytest tests/python/test_parse_pool.py tests/python/test_parse_isolation.py -x -q
```
All must pass.

---

## 8. Configuration Is Flat Namespace Without Validation

### Problem
`src/ai_librarian/config/` loads YAML/TOML into a flat object accessed via dictionary syntax (`config.indexer["max_workers"]`, `config.websearch`, `config.max_summary_chars`). There is no:
- Schema validation (required fields, types, ranges)
- Default value documentation in code
- Type safety (string vs int confusion)

Misconfiguration is discovered at pipeline runtime, not at startup.

### Files to Touch
- `src/ai_librarian/config/model.py`
- `src/ai_librarian/config/materialize.py`
- `src/ai_librarian/config/loader.py`
- `src/ai_librarian/config/defaults.py`

### Implementation Trace

**Step 8.1** — Read `config/model.py` in full.

Search for:
```
class Config
```
or the top-level config class definition. Note how fields are currently defined (likely plain attributes or dict access).

**Step 8.2** — Define a typed config structure without dataclasses.

Since dataclasses are not allowed, use plain classes with `__init__` and type annotations:

```python
class IndexerConfig:
  def __init__(self, max_workers: int = 4, max_summary_chars: int = 300,
               max_context_lines: int = 15, parse_idle_timeout_s: float = 120.0,
               compile_db_fallback_fatal: bool = False,
               ...):
    self.max_workers = max_workers
    self.max_summary_chars = max_summary_chars
    ...
    self._validate()

  def _validate(self):
    if self.max_workers < 1:
      raise ValueError("max_workers must be >= 1")
    ...
```

**Step 8.3** — Add validation at load time.

In `loader.py` or `materialize.py`, after loading the raw YAML/TOML dict, construct the typed config objects. If any required field is missing or has the wrong type, raise `ConfigError` immediately.

**Step 8.4** — Replace dictionary access with attribute access.

Search `src/` for:
```
config\["[a-z_]+"\]
```
Replace each with `config.<section>.<field>` (e.g., `config.indexer["max_workers"]` → `config.indexer.max_workers`).

**Step 8.5** — Format and lint.

```bash
format_file --path src/ai_librarian/config/model.py --formatter yapf --config_path .style.yapf
format_file --path src/ai_librarian/config/loader.py --formatter yapf --config_path .style.yapf
format_file --path src/ai_librarian/config/materialize.py --formatter yapf --config_path .style.yapf
ruff check src/ai_librarian/config/model.py src/ai_librarian/config/loader.py src/ai_librarian/config/materialize.py
```

**Step 8.6** — Verification.

Run config tests:
```bash
python -m pytest tests/python/ -k config -x -q
```
All must pass. Write a scratch test that passes an invalid config (e.g., `max_workers = 0`) and asserts `ConfigError` is raised at load time.

---

## 9. Source Loading and Cleanup Logic Is Scattered

### Problem
`src/ai_librarian/cli.py` manages source lifecycle across multiple functions:
- `load_source()` → `LoadedSource`
- `cleanup_loaded_source(loaded)` in `finally` blocks
- `_build_pipeline()` has its own cleanup on `BaseException`
- `_index_one()` has cleanup in `finally`

Cleanup responsibility is split between `_index_one` (finally) and `_build_pipeline` (except BaseException), creating a subtle ownership contract.

### Files to Touch
- `src/ai_librarian/cli.py`

### Implementation Trace

**Step 9.1** — Read `_index_one` and `_build_pipeline` in full.

Search for:
```
def _index_one(
```
and
```
def _build_pipeline(
```
Read both functions completely. Note every call to `cleanup_loaded_source` and every `try/finally` block.

**Step 9.2** — Create a context manager for source lifecycle.

Add to `cli.py`:

```python
@contextlib.contextmanager
def loaded_source(target, config, ...):
  """Acquire a source, yield it, and guarantee cleanup exactly once."""
  loaded = load_source(target, config, ...)
  try:
    yield loaded
  finally:
    cleanup_loaded_source(loaded)
```

**Step 9.3** — Replace all manual try/finally cleanup with the context manager.

In `_index_one`, replace:

```
<<<<<<< SEARCH
  loaded = load_source(...)
  try:
    package = loaded.package
    ...
    pipeline = IndexPipeline(...)
    stats = pipeline.run()
  finally:
    cleanup_loaded_source(loaded)
=======
  with loaded_source(target, config, ...) as loaded:
    package = loaded.package
    ...
    pipeline = IndexPipeline(...)
    stats = pipeline.run()
>>>>>>> REPLACE
```

Remove the duplicate `cleanup_loaded_source` call from `_build_pipeline`'s `except BaseException` block — cleanup now happens exactly once in the context manager.

**Step 9.4** — Format and lint.

```bash
format_file --path src/ai_librarian/cli.py --formatter yapf --config_path .style.yapf
ruff check src/ai_librarian/cli.py
```

**Step 9.5** — Verification.

Run CLI tests:
```bash
python -m pytest tests/python/test_cli.py -x -q
```
All must pass. Write a scratch test that verifies `cleanup_loaded_source` is called exactly once even when `pipeline.run()` raises.

---

## 10. No Circuit Breaker for Repeated LLM Failures

### Problem
`src/ai_librarian/llm/gateway.py` has:
- Retry with exponential backoff (tenacity)
- Model stack rotation (left-to-right)
- Cool-off period (60s) on failure
- Primary re-promotion after cool-off

But no circuit breaker: if an endpoint is persistently unhealthy, the gateway keeps trying it after each cool-off, wasting time and potentially cascading failures.

### Files to Touch
- `src/ai_librarian/llm/gateway.py`

### Implementation Trace

**Step 10.1** — Read `_StackEntry` and the stack iteration logic.

Search for:
```
class _StackEntry:
```
Read how failures are handled (cool-off, re-promotion). Note `COOL_OFF_S = 60.0`.

**Step 10.2** — Add a `CircuitBreaker` class.

Add to `gateway.py`:

```python
class CircuitBreaker:
  """Circuit breaker per endpoint: fail-fast after N consecutive failures."""

  def __init__(self, failure_threshold=5, recovery_timeout=60.0):
    self._failure_threshold = failure_threshold
    self._recovery_timeout = recovery_timeout
    self._failures = 0
    self._opened_at = None
    self._lock = threading.Lock()

  def record_success(self):
    with self._lock:
      self._failures = 0
      self._opened_at = None

  def record_failure(self):
    with self._lock:
      self._failures += 1
      if self._failures >= self._failure_threshold and self._opened_at is None:
        self._opened_at = time.monotonic()

  def allow_request(self):
    with self._lock:
      if self._opened_at is None:
        return True  # closed
      if time.monotonic() - self._opened_at >= self._recovery_timeout:
        self._opened_at = None  # half-open: allow one trial
        self._failures = 0
        return True
      return False  # open: fail fast
```

**Step 10.3** — Wire the circuit breaker into `_StackEntry`.

Add a `circuit_breaker` field to `_StackEntry.__init__`. Before calling `transport.chat()`, check `circuit_breaker.allow_request()`. If `False`, skip this endpoint immediately (rotate to next) without calling the transport.

On success: `circuit_breaker.record_success()`. On failure: `circuit_breaker.record_failure()`.

**Step 10.4** — Format and lint.

```bash
format_file --path src/ai_librarian/llm/gateway.py --formatter yapf --config_path .style.yapf
ruff check src/ai_librarian/llm/gateway.py
```

**Step 10.5** — Verification.

Run gateway tests:
```bash
python -m pytest tests/python/ -k gateway -x -q
```
Write a scratch test that creates a `CircuitBreaker(failure_threshold=2, recovery_timeout=1.0)`, records 2 failures, asserts `allow_request()` returns `False`, sleeps 1s, asserts it returns `True` (half-open).

---

## 11. Brittle Coupling Through "Canonical Order" Lists

### Problem
Several modules rely on positional/list ordering that is undocumented in the type system:

- `parsing/adapters.py`: `adapter_classes()` returns `_ADAPTER_CLASSES` ordered Python, then C++. The docstring admits this order is "load-bearing." No test enforces it.
- `indexer/lanes.py`: Lane keys are `f"{language}:{raw_import}"`, but fusion/rerank logic has no explicit dependency declaration.

### Files to Touch
- `src/ai_librarian/parsing/adapters.py`
- `src/ai_librarian/indexer/lanes.py`

### Implementation Trace

**Step 11.1** — Read `adapter_classes()` and `_ADAPTER_CLASSES` in `adapters.py`.

Search for:
```
_ADAPTER_CLASSES
```
Note the order and any comment explaining why Python comes before C++.

**Step 11.2** — Replace positional ordering with explicit priority.

Add a `PRIORITY` class attribute to each adapter class (e.g., `PythonAdapter.PRIORITY = 10`, `CppAdapter.PRIORITY = 20`). Replace `adapter_classes()` with:

```python
def adapter_classes():
  return tuple(sorted(_ADAPTER_CLASSES, key=lambda c: c.PRIORITY))
```

**Step 11.3** — Add a test enforcing canonical order.

In `tests/python/test_adapter_registration.py`, add:

```python
def test_adapter_classes_canonical_order():
  classes = adapter_classes()
  names = [c.__name__ for c in classes]
  assert "PythonAdapter" in names
  assert "CppAdapter" in names
  assert names.index("PythonAdapter") < names.index("CppAdapter")
```

**Step 11.4** — For `lanes.py`, make lane keys explicit.

The `verdict_key()` function already tags with language. Ensure all consumers call `split_verdict_key()` instead of parsing the string manually. Search for `split(":"` in `src/` related to lane keys and replace with `split_verdict_key()`.

**Step 11.5** — Format and lint.

```bash
format_file --path src/ai_librarian/parsing/adapters.py --formatter yapf --config_path .style.yapf
format_file --path src/ai_librarian/indexer/lanes.py --formatter yapf --config_path .style.yapf
ruff check src/ai_librarian/parsing/adapters.py src/ai_librarian/indexer/lanes.py
```

**Step 11.6** — Verification.

```bash
python -m pytest tests/python/test_adapter_registration.py -x -q
```
All must pass.

---

## 12. Summary Checklist for the Implementer

| # | Task | Files | Status |
|---|------|-------|--------|
| 1 | RateLimiter: sleep outside lock | `llm/gateway.py` | ☐ |
| 2 | IndexStore: capability-based seam | `storage/base.py`, `storage/sqlite_store.py`, `storage/postgres_store.py`, `query/engine.py` | ☐ |
| 3 | Record `with_changes()`, eliminate `vars()` | `models.py`, `cli.py` | ☐ |
| 4 | Error handling taxonomy | `cli.py`, `indexer/pipeline.py`, `indexer/errors.py` | ☐ |
| 5 | Extract `PipelineOrchestrator` | `indexer/pipeline.py`, new `indexer/orchestrator.py` | ☐ |
| 6 | SummarizeStage: stateless context | `indexer/summarize.py` | ☐ |
| 7 | Tests: no private internals | `tests/python/test_parse_pool.py`, `tests/python/test_parse_isolation.py` | ☐ |
| 8 | Typed config with validation | `config/model.py`, `config/loader.py`, `config/materialize.py` | ☐ |
| 9 | Source lifecycle context manager | `cli.py` | ☐ |
| 10 | Circuit breaker for LLM gateway | `llm/gateway.py` | ☐ |
| 11 | Explicit adapter priority, lane keys | `parsing/adapters.py`, `indexer/lanes.py` | ☐ |

**Do not commit** until the reviewer approves the full diff. Run `ruff check` and `format_file` on every file before presenting for review.

---

**End of document.**