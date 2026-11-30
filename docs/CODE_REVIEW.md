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

**Overall Assessment:** Production-ready for its stated scope (Phase 3/4), with some areas for improvement as detailed below.

---

## 1. Architecture & Design

### 1.1 Strengths

#### Two-Phase Discovery Protocol (Excellent)
The core architectural decision — separating **search** (`search_library`) from **fetch** (`fetch_symbol_source`) — is brilliant. This mirrors how human developers work: first discover what exists, then read the actual source. The design allows:
- Fast hybrid search (lexical + vector) over compressed summaries
- On-demand source resolution with multiple fallback strategies
- Clean MCP tool exposure (exactly 2 tools)

#### Pipeline Architecture (Indexer)
The `IndexPipeline` in `pipeline.py` implements a well-structured multi-stage pipeline:
1. **Parse** → Language adapters extract symbols + imports
2. **Import Gate** → Classify imports (INTERNAL/KNOWN/EXTERNAL)
3. **Graph** → Build dependency graph, SCC collapse, topological leveling
4. **Summarize** → LLM generates summaries bottom-up (leaf-first)
5. **Persist** → Atomic writes to SQLite with FTS5 + vec0

Each stage has clear inputs/outputs and the failure policy (skip+warn+tally, never crash) is consistently applied.

#### Capability-Based Storage Interface
The `IndexStore` abstraction in `storage/base.py` uses a capability system (`CAP_FTS5`, `CAP_VECTOR_SEARCH`, `CAP_ATOMIC_MULTI_KEY`) rather than assuming features. This allows:
- Clean backend swapping (SQLite v1 → future KV store)
- Graceful degradation when capabilities missing
- Explicit `UnsupportedCapabilityError` for unsupported operations

#### Transport Seam Pattern (LLM & WebSearch)
Both LLM gateway (`transport.py`) and websearch (`http.py`, `search.py`) use a **transport seam** — the only place touching the network. Tests inject scripted doubles (`FakeLLM`, `FakeHttp`). This is exemplary testable design.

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

#### Configuration Complexity (`config.py` - 26K chars)
The config system supports: CLI flags → env vars (`AI_LIBRARIAN_*`) → TOML/YAML → defaults, with provider stacks, model aliases, and nested overrides. While powerful, it's complex:
- `load_config()` is ~400 lines
- Multiple coercion paths (`_materialize`, `_coerce_profile`, etc.)
- Provider stack resolution with fallbacks

**Risk:** Configuration bugs are hard to debug. Consider simplifying or adding more integration tests.

---

## 2. Code Quality & Style

### 2.1 Strengths

#### Consistent Google Style (2-space indent)
All Python code follows Google style with 2-space indentation (enforced by `.style.yapf`). The codebase is clean and readable.

#### Namedtuple-Based Data Contracts (`models.py`)
Using `collections.namedtuple` with explicit `to_dict()`/`from_dict()` provides:
- Immutable, lightweight records
- Explicit serialization boundaries
- Runtime validation at storage/process boundaries
- Clear contracts without heavy dependencies (no pydantic)

#### **Deliberate Absence of Static Type Annotations**
The project intentionally avoids Python type annotations (PEP 484) as a design constraint. Instead:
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

### 2.2 Concerns

#### Inconsistent Private Naming
Some modules use `_snake_case` for private functions, others use `CamelCase` for private classes. Not a blocker but inconsistent.

#### Long Functions
Several functions exceed 100 lines:
- `IndexPipeline.run()` ~200 lines
- `IndexPipeline._process_item_inner()` ~150 lines
- `load_config()` ~400 lines
- `SQLiteIndexStore.__init__()` ~150 lines

**Recommendation:** Extract helper methods to improve readability and testability.

---

## 3. Testing

### 3.1 Strengths

#### Real Fixtures, No Mocks Where It Matters
Tests use **real SQLite**, **real parsers** (tree-sitter), **real source trees** in tmpdirs. Only LLM/http are doubled. This catches integration bugs.

#### Deterministic FakeLLM
`FakeLLM` in `transport.py` provides:
- Scripted response queues per model
- Invocation logging for assertions
- Deterministic SHA256-based embeddings
- Error injection (`queue_error`)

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

#### Missing: Error Path Coverage
Some error paths lack tests:
- `SQLiteIndexStore` corruption recovery
- `ImportGate` with malformed imports
- Websearch redirect loops (> max hops)
- LLM gateway stack rotation under sustained failure

#### Missing: Performance/Load Tests
No benchmarks for:
- Indexing large packages (1000+ files)
- Search latency with 100k+ symbols
- Memory usage during graph building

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

#### No Eval/Exec
No dynamic code execution found. LLM outputs are validated as JSON before use.

#### Parameterized SQL
All SQLite queries use parameterized statements. No string interpolation in SQL.

### 4.2 Concerns

#### Config File Parsing (TOML/YAML)
`load_config()` uses `tomllib` (stdlib, safe) and `yaml.safe_load` (safe). However, the config file is user-controlled. Ensure:
- No arbitrary object deserialization (safe_load prevents this)
- Size limits on config files (not currently enforced)

#### Git Operations in `source_loader.py`
`_git_clone()` uses `subprocess.run()` with user-supplied URLs. While args are passed as list (no shell injection), consider:
- Timeout on clone (currently no timeout)
- Depth limit (currently `--depth=1`, good)
- URL validation before clone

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
All operations serialize on one lock. Current architecture (CLI index + MCP stdio) is single-threaded, so this is not a bottleneck today. If the server model changes to HTTP/concurrent, WAL mode + connection pooling would be needed.

#### Graph Memory (`graph.py`)
`SymbolGraph` loads all symbols into memory:
```python
self.symbols: dict[str, ExtractedSymbol] = {}
self.edges: dict[str, list[CallEdge]] = defaultdict(list)
```
For large packages (e.g., PyTorch, LLVM), this could be hundreds of MB.

**Recommendation:** Streaming/iterative graph algorithms or disk-backed structures for large packages.

#### No Embedding Batching
Each symbol/item gets individual `embed()` call. The gateway could batch embeddings for efficiency.

#### FTS5 Tokenizer
Uses default tokenizer. For code search, a custom tokenizer (splitting on `_`, `::`, `.`, camelCase) would improve recall.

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

#### C++ Include Resolution Heuristics
`_cpp_roots()` extracts first path component from includes:
```python
# <eigen3/Eigen/Dense> → "eigen3"
# "geom/shape.hpp" → "geom"
```
**Issue:** System includes like `<boost/version.hpp>` become `boost` (correct), but `<sys/socket.h>` becomes `sys` (not in known roots → EXTERNAL). This may misclassify system headers.

**Fix:** Expand `_CPP_ROOTS` with common system prefixes, or check against known system header lists.

#### Deferred Item Cascade
When a dependency fails, consumers are deferred. But the cascade logic in `_process_item_inner()`:
```python
for member in item["members"]:
    self._deferred_mark(member, "cascade", dep_error)
```
This defers *all* members of a consumer item if *any* dependency failed. Could over-defer if only one dependency failed.

#### Filestamp Race Condition
```python
def _filestamps_match(self, path, current_filestamp):
    stored = self._store.get_filestamps(path)
    return stored == current_filestamp
```
Between check and write, file could be modified. Low risk for CLI but possible.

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

#### Magic Strings in Storage Keys
`sqlite_store.py` uses string keys like `"pkg:{pkg_id}:pass1"`, `"filestamp:{path}"`. No central key schema. Risk of typos.

**Recommendation:** Centralize key patterns in a `keys.py` module.

---

## 8. Documentation

### 8.1 Strengths

#### README.md Comprehensive
Covers: architecture, phases, config, CLI, MCP, development workflow.

#### Inline Documentation Excellent
Module docstrings serve as architecture decision records (ADRs).

#### Config Example Annotated
`config.example.yaml` has extensive comments explaining every option.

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

### 9.2 `src/ai_librarian/config.py` (26K chars)
**Verdict:** Powerful but complex. The precedence chain works but `load_config()` is a 400-line function. Consider splitting into `ConfigLoader` class with methods per source.

### 9.3 `src/ai_librarian/storage/sqlite_store.py` (14K chars)
**Verdict:** Solid implementation. Atomic transactions, proper FTS5/vec0 setup, filestamp tracking.
**Concerns:** Single connection, no WAL mode explicitly set, no connection pooling.

### 9.4 `src/ai_librarian/indexer/pipeline.py` (48K chars)
**Verdict:** Functional but needs refactoring. The `_process_item_inner` method does too much (prompt building, LLM call, validation, persistence, deferral). Split into `SummarizationWorker` class.

### 9.5 `src/ai_librarian/llm/gateway.py` (12K chars)
**Verdict:** Well-designed. Token bucket rate limiting, stack rotation with cool-off, JSON enforcement with retries. Good separation from transport.

### 9.6 `src/ai_librarian/parsing/cpp_adapter.py` (17K chars)
**Verdict:** Impressive tree-sitter usage. Handles header/impl merge, out-of-line definitions, templates. Complex but correct.
**Nit:** `_merge_header_and_impl` is 100+ lines — consider splitting.

### 9.7 `src/ai_librarian/websearch/search.py` (17K chars)
**Verdict:** Clean backend chain with graceful degradation. Each backend normalizes to common schema. SSRF guard integration correct.

---

## 10. Prioritized Recommendations

### P0 (Critical - Do Soon)
1. **Fix import gate shadowing bug** — check known ecosystem before local modules
2. **Add timeout to git clone** in `source_loader.py`

### P1 (High - Next Sprint)
1. **Refactor `IndexPipeline`** into smaller classes
2. **Centralize storage key patterns** in `storage/keys.py`
3. **Add concurrency tests** for SQLite store (future-proofing if server model changes)

### P2 (Medium - Technical Debt)
4. **Split long functions** (>100 lines) across codebase
5. **Add embedding batching** in gateway
6. **Custom FTS5 tokenizer** for code search
7. **Config size limits** and validation
8. **Add migration framework** for storage schema

### P3 (Low - Polish)
9. **Generate API docs** (pdoc/Sphinx)
10. **Architecture diagrams** in docs/
11. **Consistent private naming** convention
12. **Add `from __future__ import annotations`**

---

## 11. Conclusion

`ai_librarian` is a **well-engineered, production-ready system** for its stated scope. The two-phase discovery protocol is a strong architectural choice, the pipeline handles real-world complexity (incremental indexing, mutual recursion, external deps), and the test suite provides high confidence.

The main risks are:
1. **Pipeline god class** — limits maintainability
2. **Import gate shadowing** — correctness bug
3. **Git clone timeout** — potential hang

Addressing the P0 items would significantly improve robustness. The codebase shows mature engineering judgment throughout — error handling, degradation, and boundary contracts are consistently well done.

---

*End of Review*