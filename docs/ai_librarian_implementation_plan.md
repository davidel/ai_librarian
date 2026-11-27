# `ai_librarian` — Comprehensive Architectural & Implementation Plan

## 1. Executive Summary & Core Vision

`ai_librarian` is a programmatic Python library, CLI tool, and Model Context Protocol (MCP) server designed to stop AI coding agents from reinventing existing functionality. While LLMs natively know standard libraries and mainstream ecosystems (`numpy`, `pandas`, `pytorch`, C++ `std`, `boost`), they routinely rewrite utilities that live in private repositories, internal monorepos, or niche open-source libraries.

`ai_librarian` solves this without bloating the coding agent's context window by splitting discovery into two phases:
1. **Capability Discovery (`search_library`):** The coding agent describes what it needs. A **Query Serving LLM** normalizes the request, executes hybrid lexical + semantic queries against a curated index, filters out poor matches, and returns compact behavioral summaries, installation commands, and portable source coordinates.
2. **On-Demand Retrieval (`fetch_symbol_source`):** Only after selecting a candidate does the coding agent fetch the exact lines of source code (from an index snapshot, local lookup paths, or a pinned GitHub commit).

---

## 2. Engineering & Coding Standards

All code across the repository must strictly adhere to the following style, tooling, and testing conventions:

### 2.1 Python Standards
* **No Type Annotations:** Do **not** use Python type hints/annotations in function signatures, variable declarations, or class attributes. Express types, contracts, and data structures clearly in Google-style docstrings (`Args:`, `Returns:`, `Raises:`) and runtime validation logic (`dataclass` or plain dictionaries/classes with explicit validation).
* **Formatting & Indentation:** Follow the **Google Python Style Guide**, modified to use **2-space indentation** everywhere (enforced via `ruff` / `yapf` configuration).
* **Docstrings:** Every module, class, and public/internal function must include a Google-style docstring documenting arguments, return values, and exceptions.
* **Testing Framework:** All Python unit and integration tests must be written using **`pytest`** (`pytest-asyncio` for async workflows), placed under `tests/python/`.

### 2.2 C++ Standards (Performance-Critical Modules)
* **Formatting:** Follow the **Google C++ Style Guide** (2-space indentation, `PointerAlignment: Left`, 80/100-column limit), enforced via a root `.clang-format` file (`BasedOnStyle: Google`).
* **Build & Test System:** All C++ components (and optional `pybind11`/`nanobind` bindings if introduced for AST/graph hot paths) must build via **`CMake`** (`>=3.24`) and execute unit tests via **`CTest`** (using GoogleTest), placed under `cpp/` and `tests/cpp/`.

---

## 3. System Architecture

```text
+-----------------------------------------------------------------------------+
|                          CODING AGENT (Claude, Cursor, etc.)                |
+--------------------------------------+--------------------------------------+
                                       | MCP (stdio / HTTP) or Python API
                                       v
+-----------------------------------------------------------------------------+
|                        MCP SERVER / PYTHON CLIENT                           |
|   Tools: search_library(...)  |  fetch_symbol_source(...)                   |
+-------------------+--------------------------------------+------------------+
                    |                                      |
                    v                                      v
+---------------------------------------+  +----------------------------------+
|         QUERY SERVING ENGINE          |  |     PORTABLE SOURCE FETCHER      |
|  1. Query Serving LLM (Rewrite/Norm)  |  |  1. Index Source Snapshot        |
|  2. Hybrid Lookup (BM25 + Vectors)    |  |  2. source_lookup_paths + rel    |
|  3. Query Serving LLM (Rerank/Filter) |  |  3. GitHub Raw @ Pinned Version  |
+-------------------+-------------------+  +----------------------------------+
                    |
                    v
+-----------------------------------------------------------------------------+
|                        STORAGE ABSTRACTION (IndexStore)                     |
|   Current: SQLite (FTS5 BM25 + sqlite-vec)  |  Future: Postgres/pgvector   |
+-----------------------------------------------------------------------------+
                    ^
                    | Incremental Upserts & Checkpoints
+-----------------------------------------------------------------------------+
|                        BOTTOM-UP INDEXER PIPELINE                           |
|  1. Source Acquisition (Local / GitHub) + Manifest InstallSpec LLM          |
|  2. LanguageAdapter (tree-sitter Python / C++) -> AST & Normalized Hashes   |
|  3. Dependency Gate (KnownEcosystemRegistry + IndexStore or --auto-index)   |
|  4. Call-Graph Tarjan SCC + Topological Sort (Leaves -> Classes -> Callers) |
|  5. Async Rate-Limited Worker Pool -> Indexer LLM -> Embeddings             |
+-----------------------------------------------------------------------------+
```

---

## 4. Data Contracts & Schemas

Because Python type annotations are omitted by project convention, data models are implemented as standard Python `@dataclass` objects (or lightweight validation wrappers) with strict runtime schema checks and explicit `to_dict()` / `from_dict()` serialization methods.

### 4.1 `InstallSpec`
Captures how a coding agent installs and imports the library owning a matched symbol.
* `method` (`str`): One of `"pip"`, `"cmake_fetchcontent"`, `"apt"`, `"conan"`, `"vcpkg"`, `"custom"`.
* `commands` (`list[str]`): Shell or CMake commands required to install/link the package.
* `import_snippet` (`str`): Canonical import or include statement (e.g., `from my_pkg.spatial import mahalanobis` or `#include <my_pkg/spatial.hpp>`).
* `prerequisites` (`list[str]`): System packages, compilers, or environment requirements.
* `notes` (`str | None`): Optional caveats (e.g., private index URL or C++ standard flag `-std=c++20`).

### 4.2 `PackageRecord`
Represents an indexed library or repository.
* `package_id` (`str`): Canonical package/library identifier (e.g., `"my_geometry_lib"`).
* `version` (`str`): SemVer string or pinned Git commit SHA.
* `language` (`str`): Primary language (`"python"`, `"cpp"`, etc.).
* `origin_type` (`str`): `"local"` or `"github"`.
* `repo_url` (`str | None`): Remote repository URL if applicable.
* `root_folder_name` (`str`): Top-level package directory name used to anchor portable paths (e.g., `"C"` when indexed from `/A/B/C`).
* `install_spec` (`InstallSpec`): Installation instructions generated at index time.
* `indexed_at` (`str`): ISO-8601 UTC timestamp.

### 4.3 `SourceCoordinate`
Machine-independent locator for any indexed symbol.
* `package_id` (`str`): Owning package ID.
* `version` (`str`): Package version/commit at index time.
* `relative_path` (`str`): Path anchored at `root_folder_name` (e.g., `"C/D/distance.py"`). Never stores machine-specific prefixes like `/A/B`.
* `start_line` (`int`): 1-indexed inclusive start line.
* `end_line` (`int`): 1-indexed inclusive end line.
* `ast_hash` (`str`): SHA-256 hash of the normalized AST body (ignoring comments and whitespace) used to detect stale metadata.

### 4.4 `SymbolMetadata`
The core searchable unit stored in the index.
* `symbol_id` (`str`): Globally unique identifier (`"<package_id>::<qualified_name>"`).
* `package_id` (`str`): Owning package ID.
* `parent_symbol_id` (`str | None`): Set when `kind == "method"`, linking to its enclosing class.
* `kind` (`str`): `"function"`, `"method"`, or `"class"`.
* `qualified_name` (`str`): Dotted or `::`-separated symbol path.
* `signature` (`str`): Full signature/declaration.
* `summary` (`str`): Concise, high-signal behavioral summary (strictly budgeted to $\le 300$ characters).
* `parameters_desc` (`dict[str, str]`): Map of parameter name to semantic meaning and expected structure.
* `returns_desc` (`str`): Description of return value or side effects.
* `keywords` (`list[str]`): 5–8 domain and algorithmic keywords generated by the Indexer LLM for BM25 indexing.
* `dependencies` (`list[str]`): Resolved `symbol_id`s invoked by this symbol.
* `dependency_tree_hash` (`str`): Combined SHA-256 of `ast_hash` plus sorted `dependency_tree_hash` values of all internal dependencies.
* `coordinates` (`SourceCoordinate`): Portable file and line coordinates.
* `source_snapshot` (`str | None`): Optional cached raw source code stored if snapshot caching was enabled.

---

## 5. Detailed Component Specifications

### 5.1 Multi-Profile Configuration (`ai_librarian/config.py`)
Configuration loads hierarchically: **CLI Flags > Environment Variables (`AI_LIBRARIAN_*`) > TOML/YAML Config File > Built-in Defaults**.
* **LLM Profiles:**
  * `indexer_llm`: `{base_url, api_key, model, temperature, max_tokens, requests_per_minute, max_concurrency}` — tuned for high-accuracy code comprehension.
  * `query_llm`: `{base_url, api_key, model, temperature, max_tokens, requests_per_minute, max_concurrency}` — tuned for low-latency query rewriting and reranking.
  * `embedding_model`: `{base_url, api_key, model, dimensions, requests_per_minute}` — generates dense vector representations.
* **Path & Ecosystem Settings:**
  * `index_db_path`: Path to SQLite database (default `~/.ai_librarian/index.db`).
  * `source_lookup_paths`: Ordered list of base directories searched when resolving `relative_path` (e.g., `["/A/B", "/opt/internal_libs"]`).
  * `known_libraries`: User-extensible mapping of language $\rightarrow$ list of well-known packages whose APIs the LLM already knows without indexing.

### 5.2 Async LLM & Embedding Gateway (`ai_librarian/llm/`)
* Uses `openai.AsyncOpenAI` configured for OpenRouter or any OpenAI-compatible endpoint.
* **Rate Limiting & Concurrency:** Each profile owns an `asyncio.Semaphore(max_concurrency)` and an async token-bucket rate limiter (`aiolimiter.AsyncLimiter`) enforcing `requests_per_minute`.
* **Structured Output Enforcement:** Prompts instruct the model to return strict JSON matching the target schema. The gateway parses and validates fields, retrying with corrective feedback up to 3 times on malformed JSON or HTTP 429/5xx errors using exponential backoff (`tenacity`).

### 5.3 Language-Agnostic AST Extraction (`ai_librarian/parsing/`)
* **`LanguageAdapter` Interface:** Defines `extract_file(file_path, content)` returning raw `ExtractedSymbol` records and module-level imports/includes.
* **Normalized AST Hashing:** Walks the `tree-sitter` syntax tree for a symbol, strips comment nodes and formatting whitespace, serializes token types and identifier literals, and computes a SHA-256 digest (`ast_hash`). Formatting-only edits do not trigger LLM re-indexing.
* **`PythonAdapter` (`tree-sitter-python`):**
  * Extracts module-level functions, classes, and methods (including `@staticmethod`, `@classmethod`, `@property`).
  * Tracks `import x`, `from x import y as z`, and intra-class `self.method()` references.
* **`CppAdapter` (`tree-sitter-cpp`):**
  * Extracts free functions, structs/classes, namespaces, templates, and member functions.
  * Merges out-of-line definitions in `.cpp` files with their declarations and doc comments in `.hpp`/`.h` headers into a single unified symbol record.
  * Tracks `#include "..."` and `#include <...>` headers.
* **`KnownEcosystemRegistry`:** Ships with curated lists of standard library modules and ubiquitous third-party libraries for Python (`numpy`, `scipy`, `pandas`, `torch`, `requests`, `pydantic`, etc.) and C++ (`std`, `boost`, `Eigen`, `fmt`, `nlohmann`, `spdlog`, etc.).

### 5.4 Bottom-Up Topological Indexer (`ai_librarian/indexer/`)
1. **Source Acquisition & `InstallSpec` Generation:**
   * Local directory: Verifies path exists, extracts `root_folder_name` (the directory name of the target package), and captures git commit SHA if inside a git repo (or content hash otherwise).
   * GitHub URL: Clones shallowly into a temporary workspace at the specified branch/tag/commit, resolves `root_folder_name`, and pins `version` to the exact commit SHA.
   * Manifest Scan: Reads root manifest files (`pyproject.toml`, `setup.py`, `CMakeLists.txt`, `conanfile.txt`, `vcpkg.json`, `Makefile`, `README.md`) and issues one `indexer_llm` call to produce `InstallSpec`.
2. **External Dependency Gate & `--auto-index`:**
   * Collects all external package imports/includes across the parsed ASTs.
   * Filters out symbols present in `KnownEcosystemRegistry` or already stored in `IndexStore`.
   * **Default Behavior:** If unresolved external packages remain, halts immediately before making symbol LLM calls and reports the missing dependencies.
   * **`--auto-index` Flag:** Attempts to locate missing dependencies via local editable installs, sibling directories in `source_lookup_paths`, or repository URLs declared in manifests. Constructs a package-level DAG and indexes upstream packages first.
3. **Symbol Call Graph & Topological Leveling:**
   * Builds a directed graph $G = (V, E)$ where an edge $u \rightarrow v$ means symbol $u$ calls or instantiates symbol $v$.
   * Runs **Tarjan's Strongly Connected Components (SCC)** algorithm to group mutually recursive functions into atomic clusters.
   * Computes topological levels from leaves (`level 0`, zero internal dependencies) upward, ensuring class methods appear in earlier levels than their enclosing class.
4. **Incremental Summarization Loop:**
   * Iterates level by level. Within each level, symbols are independent and processed concurrently by the async worker pool.
   * **Staleness Check:** Computes `dependency_tree_hash`. If `symbol_id` exists in `IndexStore` with an identical `dependency_tree_hash`, skips LLM summarization completely.
   * **Context Assembly for Indexer LLM:**
     * *For functions/methods:* Feeds the symbol's source code, enclosing class attributes/header (if a method), and the already-indexed `summary` + `signature` of every internal dependency.
     * *For classes:* Feeds the class definition/fields plus the already-indexed summaries of its methods to generate a cohesive class-level summary.
   * Generates embedding vector from `"{qualified_name} {signature} {summary} {' '.join(keywords)}"` and immediately upserts the `SymbolMetadata` record into `IndexStore` (providing automatic crash-resume checkpointing).

### 5.5 Storage Abstraction (`ai_librarian/storage/`)
* **`IndexStore` Base Interface:** Defines async methods:
  * `initialize()`, `close()`
  * `upsert_package(package_record)`, `get_package(package_id)`
  * `upsert_symbol(symbol_metadata, embedding_vector)`, `get_symbol(symbol_id)`, `get_symbol_hashes(package_id)`
  * `search_bm25(query_text, language, limit)`
  * `search_vector(query_embedding, language, limit)`
  * `delete_stale_symbols(package_id, valid_symbol_ids)`
* **`SQLiteIndexStore` Implementation:**
  * Uses WAL mode (`PRAGMA journal_mode=WAL`) for safe concurrent reads during indexing.
  * Relational tables: `packages`, `symbols`, `symbol_dependencies`.
  * Lexical search table: `CREATE VIRTUAL TABLE symbols_fts USING fts5(symbol_id UNINDEXED, qualified_name, summary, keywords, parameters_desc, tokenize='porter unicode61');` queried with `bm25()`.
  * Vector search table: `CREATE VIRTUAL TABLE symbols_vec USING vec0(symbol_id TEXT PRIMARY KEY, embedding FLOAT[...]);` via `sqlite-vec`.

### 5.6 Query Serving Engine & Portable Source Fetcher (`ai_librarian/query/`)
* **Query Serving Flow (`search_library`):**
  1. Accepts structured inputs from the coding agent: `intent`, `language`, `inputs`, `outputs`, `constraints`, `top_k`.
  2. **Query Normalization (`query_llm`):** Rewrites the request into 1–3 targeted sub-queries (expanding domain synonyms, canonical API verbs, and keyword phrases).
  3. **Hybrid Retrieval & RRF:** For each sub-query, runs `search_bm25` and `search_vector` in parallel, fusing rankings via **Reciprocal Rank Fusion (RRF)**:
     $$\text{RRF}(d) = \sum_{r \in R} \frac{1}{k + \text{rank}_r(d)} \quad (k = 60)$$
  4. **Candidate Verification & Filtering (`query_llm`):** Evaluates top fused metadata cards against the original coding agent request. Discards false positives (returning an empty list if nothing genuinely satisfies the intent) and attaches a brief `relevance_reason` plus deduplicated `InstallSpec` per matched package.
* **Source Resolution Chain (`fetch_symbol_source`):**
  1. Look up `SymbolMetadata` in `IndexStore`.
  2. If `source_snapshot` is populated in the index, return it directly.
  3. Otherwise, iterate through `config.source_lookup_paths`, checking if `<lookup_path>/<coordinates.relative_path>` exists on disk. If found, read lines `[start_line..end_line]`, re-compute `ast_hash`, and attach a warning header if the file on disk has drifted from the indexed `ast_hash`.
  4. Otherwise, if `package.origin_type == "github"`, fetch the raw file at `https://raw.githubusercontent.com/<owner>/<repo>/<version>/<repo_relative_path>`, slice `[start_line..end_line]`, and return it.
  5. If `include_internal_deps=True`, recursively attach the source code of direct internal `dependencies` (bounded by depth=1 to protect context size).

---

## 6. Repository Directory Layout

```text
ai_librarian/
├── pyproject.toml                   # Python packaging, ruff/pytest config (no mypy/typing deps)
├── CMakeLists.txt                   # Root CMake configuration for C++ components & CTest
├── .clang-format                    # Google C++ Style configuration
├── config.example.toml              # Documented multi-model & lookup_paths configuration
├── src/
│   └── ai_librarian/
│       ├── __init__.py
│       ├── config.py                # Layered configuration loader
│       ├── models.py                # Untyped dataclasses + JSON serialization/validation
│       ├── client.py                # High-level LibrarianClient API
│       ├── llm/
│       │   ├── __init__.py
│       │   ├── gateway.py           # AsyncOpenAI wrapper, rate limiting, retries
│       │   └── prompts.py           # Prompt templates for InstallSpec, Summary, Query & Rerank
│       ├── parsing/
│       │   ├── __init__.py
│       │   ├── base.py              # LanguageAdapter interface & normalized AST hasher
│       │   ├── registry.py          # KnownEcosystemRegistry (Python & C++)
│       │   ├── python_adapter.py    # tree-sitter-python parser
│       │   └── cpp_adapter.py       # tree-sitter-cpp parser
│       ├── indexer/
│       │   ├── __init__.py
│       │   ├── source_loader.py     # Local & GitHub source acquisition
│       │   ├── graph.py             # Call graph, Tarjan SCC, topological leveling
│       │   └── pipeline.py          # Incremental indexing & --auto-index orchestrator
│       ├── storage/
│       │   ├── __init__.py
│       │   ├── base.py              # IndexStore interface
│       │   └── sqlite_store.py      # SQLite FTS5 + sqlite-vec implementation
│       ├── query/
│       │   ├── __init__.py
│       │   ├── engine.py            # Query Serving LLM + hybrid RRF search
│       │   └── fetcher.py           # Snapshot / source_lookup_paths / GitHub fetcher
│       ├── mcp_server.py            # FastMCP server exposing search_library & fetch_symbol_source
│       └── cli.py                   # CLI entrypoint (index, search, fetch, serve, status)
├── cpp/                             # Optional C++ acceleration modules (e.g., fast AST/graph ops)
│   ├── CMakeLists.txt
│   ├── include/ai_librarian/
│   └── src/
└── tests/
    ├── python/                      # pytest suite
    │   ├── conftest.py
    │   ├── test_storage_sqlite.py
    │   ├── test_parsing_python.py
    │   ├── test_parsing_cpp.py
    │   ├── test_graph_topo.py
    │   ├── test_indexer_pipeline.py
    │   ├── test_query_engine.py
    │   ├── test_fetcher.py
    │   └── test_mcp_server.py
    └── cpp/                         # CTest / GoogleTest suite
        ├── CMakeLists.txt
        └── test_core.cpp
```

---

## 7. Phased Implementation Plan

### Phase 1: Project Scaffolding, Configuration, LLM Gateway & Storage
* **Tasks:**
  1. Initialize `pyproject.toml`, `.clang-format` (Google C++ style), `CMakeLists.txt` (enabling `CTest`), and `ruff` linter rules enforcing Google Python style with 2-space indentation and zero type-annotation rules.
  2. Implement `models.py` with runtime validation and JSON round-trip methods (no typing annotations).
  3. Implement `config.py` supporting TOML/YAML files, `AI_LIBRARIAN_*` environment variables, and CLI overrides for `indexer_llm`, `query_llm`, `embedding_model`, and `source_lookup_paths`.
  4. Implement `llm/gateway.py` with `AsyncOpenAI`, `aiolimiter`, `tenacity` backoff, and JSON schema validation.
  5. Implement `storage/base.py` and `storage/sqlite_store.py` using SQLite `FTS5` and `sqlite-vec`, supporting partial symbol updates and hash lookups.
* **Exit Criteria (`pytest`):**
  * `pytest tests/python/test_storage_sqlite.py` passes BM25 ranking, vector nearest-neighbor search, partial updates without full index rewrites, and crash-resume hash queries.

### Phase 2: `tree-sitter` Adapters & Topological Dependency Graph
* **Tasks:**
  1. Implement `parsing/base.py` with `LanguageAdapter` and deterministic AST normalization/hashing.
  2. Implement `parsing/python_adapter.py` using `tree-sitter-python` to extract functions, classes, methods, docstrings, line ranges, and outbound calls/imports.
  3. Implement `parsing/cpp_adapter.py` using `tree-sitter-cpp` to extract functions, classes/structs, methods (merging `.hpp` declarations with `.cpp` definitions), and `#include` directives.
  4. Implement `parsing/registry.py` containing Python and C++ standard/common library allowlists.
  5. Implement `indexer/graph.py` with Tarjan's SCC cycle compression and bottom-up topological level generation.
* **Exit Criteria (`pytest`):**
  * `pytest tests/python/test_parsing_python.py tests/python/test_parsing_cpp.py tests/python/test_graph_topo.py` verifies exact line coordinates, comment-invariant AST hashes, C++ header/source pairing, and leaf-first ordering on cyclic and hierarchical graphs.

### Phase 3: Incremental Indexer Pipeline & `--auto-index`
* **Tasks:**
  1. Implement `indexer/source_loader.py` for local folders (computing portable `root_folder_name` + `relative_path`) and GitHub repositories (shallow clone + commit SHA pinning).
  2. Implement manifest discovery and `InstallSpec` generation via `indexer_llm`.
  3. Implement the dependency gate (fail-fast by default on unknown external dependencies; recursive package DAG indexing when `--auto-index` is enabled).
  4. Implement `indexer/pipeline.py` driving the async rate-limited worker pool level by level, skipping unchanged `dependency_tree_hash` entries, embedding summaries, and checkpointing each symbol to `SQLiteIndexStore`.
* **Exit Criteria (`pytest`):**
  * `pytest tests/python/test_indexer_pipeline.py` verifies: (a) fail-fast on missing external dependency, (b) `--auto-index` resolution of a sibling package, (c) resume after simulated mid-run crash with zero redundant LLM calls, and (d) incremental re-indexing of only modified leaves and their transitive callers.

### Phase 4: Query Serving Engine & Portable Source Fetcher
* **Tasks:**
  1. Implement `query/engine.py`: Query Serving LLM query expansion $\rightarrow$ parallel BM25 + vector search $\rightarrow$ RRF merge $\rightarrow$ Query Serving LLM filtering & reranking (supporting empty-result returns when no candidate qualifies).
  2. Implement `query/fetcher.py`: 3-tier source resolution (`source_snapshot` $\rightarrow$ `source_lookup_paths` + `relative_path` $\rightarrow$ GitHub raw URL at pinned commit) with `ast_hash` drift detection.
* **Exit Criteria (`pytest`):**
  * `pytest tests/python/test_query_engine.py tests/python/test_fetcher.py` verifies semantic recall on synonym queries, empty results on unrelated queries, portable path resolution after relocating a local repo to a new directory listed in `source_lookup_paths`, and staleness warnings when local files change post-indexing.

### Phase 5: Python SDK, CLI & MCP Server Integration
* **Tasks:**
  1. Implement `client.py` (`LibrarianClient`) providing clean async/sync methods for indexing, searching, and fetching.
  2. Implement `cli.py` commands: `index`, `search`, `fetch`, `serve`, and `status`.
  3. Implement `mcp_server.py` exposing `search_library` and `fetch_symbol_source` over `stdio` and Streamable HTTP transports.
  4. Build any C++ performance modules (if needed) under `cpp/` and verify with `cmake --build` and `ctest`.
* **Exit Criteria (`pytest` & `ctest`):**
  * Full `pytest` suite passes, `ctest` passes, and an end-to-end MCP client test successfully discovers an indexed function and fetches its source code.

---

## 8. Open Questions & Engineering Items to Verify Later

1. **Python Dynamic Method Resolution (`obj.method()`):**
   * *Context:* `tree-sitter` provides syntactic ASTs without full static type inference. When function `f()` calls `tracker.update()`, `tracker`'s class may not be syntactically obvious without type hints.
   * *Verification Item:* Test whether matching method names across classes imported in the same file provides sufficient dependency context, or whether the Indexer LLM should be given a lightweight read-only `lookup_indexed_symbol(name)` tool call during summarization.
2. **C++ Template Heavy Libraries & Macro Expansion:**
   * *Context:* Header-only C++ libraries rely heavily on templates and preprocessor macros that can obscure function signatures in raw `tree-sitter-cpp` output.
   * *Verification Item:* Benchmark `CppAdapter` against real-world C++ headers (e.g., `Eigen` or `nlohmann/json`-style code) to verify that template parameter lists and `namespace` qualifiers are cleanly captured in `qualified_name` and `signature`.
3. **Embedding Vector Dimension Consistency in `sqlite-vec`:**
   * *Context:* `sqlite-vec` `vec0` tables fix their float array length when created (e.g., `1536` vs `768`).
   * *Verification Item:* Store `embedding_model` and `embedding_dim` in a SQLite `schema_meta` table on initialization; raise an explicit error instructing the user to run `ai-librarian reindex-embeddings` if they switch to an embedding model with a different output dimension.
4. **Query Serving Latency vs. Accuracy (`smart` vs. `fast` mode):**
   * *Context:* Running two LLM calls per search (Query Rewriter + Candidate Reranker) plus an embedding API call can add 1.5–3.5 seconds of latency inside a coding agent's tool loop.
   * *Verification Item:* Benchmark end-to-end search latency using fast OpenRouter models (e.g., `google/gemini-2.5-flash` or `openai/gpt-4o-mini`) and expose a `fast=True` flag that bypasses the LLM calls for direct hybrid RRF retrieval when ultra-low latency is required.
5. **Monorepo Sub-Package Anchoring:**
   * *Context:* A single GitHub repository often contains multiple independent libraries (`libs/math`, `libs/io`), each with its own `CMakeLists.txt` or `pyproject.toml`.
   * *Verification Item:* Ensure `source_loader.py` accepts subpath URLs (e.g., `https://github.com/org/repo/tree/main/libs/math`) so `root_folder_name` anchors to `math` rather than the monorepo root, while still constructing valid GitHub raw URLs for `fetch_symbol_source`.
6. **C++ Offloading Threshold (`cpp/`):**
   * *Context:* `tree-sitter` and `sqlite-vec` already execute in compiled C under the hood.
   * *Verification Item:* Profile AST hashing and Tarjan SCC graph construction on a 10,000-file repository first; only move graph/AST normalization into `cpp/` (built via `CMake` and tested via `CTest`) if Python processing exceeds ~1–2 seconds per thousand files.