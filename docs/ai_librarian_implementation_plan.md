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
* **No Type Annotations:** Do **not** use Python type hints/annotations in function signatures, variable declarations, or class attributes. Express types, contracts, and data structures clearly in Google-style docstrings (`Args:`, `Returns:`, `Raises:`) and runtime validation logic via the data-contract shapes of §4 (namedtuple records, plain classes, `SimpleNamespace`).
* **Formatting & Indentation:** Follow the **Google Python Style Guide**, modified to use **2-space indentation** everywhere (enforced via `ruff` / `yapf` configuration).
* **Docstrings:** Every class and public/internal function must include a Google-style docstring documenting arguments, return values, and exceptions; modules use a short purpose statement.
* **Testing Framework:** All Python unit and integration tests must be written using **`pytest`**, placed under `tests/python/`. Concurrency is thread-pool based; tests are plain synchronous functions.
* **LLM Test Seam:** The gateway transport is injectable (§5.2); tests run fully offline — no network, no API keys. `FakeLLM` (in `tests/python/conftest.py`) is a scripted double returning queued payloads (valid JSON, malformed strings, or `TransportError`s) and logging every invocation; assertions verify behavior via `fake.invocations` (retries exercised, unchanged symbols skipped on re-index, injection attempts neutralized). Semantic-recall tests use a scripted embedder with a hand-designed vector table — a hash-based `FakeLLM.embed` cannot encode synonym similarity.
* **Logging:** Use the standard `logging` module for everything — **no `print()` anywhere** — via module-level root calls (`logging.info(...)` / `logging.warning(...)` / `logging.error(...)`); never instantiate per-module loggers with `getLogger`. Adopt Google-style compact logging (modeled on [py_misc_utils/alog.py](https://github.com/davidel/py_misc_utils/blob/main/py_misc_utils/alog.py)): extended levels `SPAM=8`, `VERBOSE=9`, `DEBUG0..3=11..14` plus standard `INFO=20`/`WARNING=30`/`ERROR=40`; compact `LEVELYYMMDD HH:MM:SS.ffffff;PID;MODULE[;EXTRA...]` header with two-character level ids (`IN`/`WA`/`ER`/`CR`/`DE`/`SP`/`VB`/`D0..D3`), one header per message line for multi-line messages; CLI flags `--log_level`, `--log_file` (default **stderr**), `--log_mod_levels` for per-module overrides, `--log_emit_extra` for extra LogRecord fields appended to each header. Logging is lazy (message strings formatted only when emitted).
* **MCP stdio Rule:** The stdio MCP server writes **only** protocol JSON-RPC to `stdout` and logs to `stderr` — any stray stdout write corrupts the framing and hangs the client. The plain CLI is the reverse: results/summaries go to `stdout`, logs go to `stderr`.
* **Failure Policy:** A single symbol's LLM failure after retries is skipped-and-logged (WARNING), counting toward a failure tally that makes the CLI exit non-zero when any occurred; `--auto-index` keeps its stop-cleanly cap behavior. On the query path, if `query_llm` is unreachable, degrade gracefully (no-rewrite retrieval with a WARNING) rather than crash.

### 2.2 C++ Standards (Performance-Critical Modules)
* **Formatting:** Follow the **Google C++ Style Guide** (2-space indentation, `PointerAlignment: Left`, 80/100-column limit), enforced via a root `.clang-format` file (`BasedOnStyle: Google`).
* **Build & Test System:** All C++ components must build via **`CMake`** (`>=3.24`) and execute unit tests via **`CTest`** (using GoogleTest), placed under `cpp/` and `tests/cpp/`.
* **Python Bindings:** If Python<->C++ bindings are needed (AST/graph hot paths), they are implemented with **pybind11** (CMake-native, header-only) — not nanobind, ctypes, or cffi. pybind11 is wired into the root CMake build from Phase 1 (with a compiled smoke module) so Phase 2+ binding targets need no build-system rework.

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
|   Implemented: SQLite (FTS5 + sqlite-vec)   |  Future: KV-style (non-SQL) |
+-----------------------------------------------------------------------------+
                    ^
                    | Incremental Upserts & Checkpoints
+-----------------------------------------------------------------------------+
|                        BOTTOM-UP INDEXER PIPELINE                           |
|  1. Source Acquisition (Local / GitHub) + Manifest InstallSpec LLM          |
|  2. LanguageAdapter (tree-sitter Python / C++) -> AST & Normalized Hashes   |
|  3. Dependency Gate (KnownEcosystemRegistry + IndexStore or --auto-index)   |
|  4. Call-Graph Tarjan SCC + Topological Sort (Leaves -> Classes -> Callers) |
|  5. Thread-Pool Rate-Limited Worker Pool -> Indexer LLM -> Embeddings       |
+-----------------------------------------------------------------------------+
```

---

## 4. Data Contracts & Schemas

Because Python type annotations are omitted by project convention, data contracts follow three shapes: read-only record-like values are `collections.namedtuple` instances (constructed with keyword arguments, `defaults=...` where required); objects with mutable state and behavior are plain Python classes; small mutable records are `types.SimpleNamespace`. Records expose explicit `to_dict()` / `from_dict()` serialization, with strict runtime checks where data crosses layers (LLM JSON output, SQLite round-trips). `SimpleNamespace` is never hydrated directly from external JSON.

### 4.1 `InstallSpec`
Captures how a coding agent installs and imports the library owning a matched symbol.
* `method` (`str`): One of `"pip"`, `"cmake_fetchcontent"`, `"apt"`, `"conan"`, `"vcpkg"`, `"custom"`.
* `commands` (`list[str]`): Shell or CMake commands required to install/link the package.
* `import_snippet` (`str`): Canonical import or include statement (e.g., `from my_pkg.spatial import mahalanobis` or `#include <my_pkg/spatial.hpp>`).
* `prerequisites` (`list[str]`): System packages, compilers, or environment requirements.
* `notes` (`str | None`): Optional caveats (e.g., private index URL or C++ standard flag `-std=c++20`).
* `derived_from` (`str | None`): The manifest file and declaration the commands were derived from (e.g., `pyproject.toml#project.name`), or `None` when inferred by the LLM rather than manifest-derived.
* `verified` (`bool`): True only if deterministic post-generation validation confirmed every command against the package's own manifest (see §5.4).

### 4.2 `PackageRecord`
Represents an indexed library or repository.
* `package_id` (`str`): Canonical package/library identifier (e.g., `"my_geometry_lib"`).
* `version` (`str`): SemVer string or pinned Git commit SHA.
* `language` (`str`): Primary language (`"python"`, `"cpp"`, etc.).
* `origin_type` (`str`): `"local"`, `"github"`, or `"git_url"` (§5.1 Private/Corporate Git Support).
* `repo_url` (`str | None`): Remote repository URL if applicable.
* `root_folder_name` (`str`): Top-level package directory name used to anchor portable paths (e.g., `"C"` when indexed from `/A/B/C`).
* `repo_subpath` (`str`): Checkout-root → package-root offset; `""` when the package root **is** the checkout root, `"libs/math"` when indexing `https://github.com/org/repo/tree/main/libs/math`. This is the only bridge between the two path anchors: `coordinates.relative_path` is **package-root-relative** (the portable notion, consumed by tier-3 lookup and cards), while remote URLs (tier 4) are **checkout-root-relative** and are built as `<raw_base>/<version>/<repo_subpath>/<relative_path>` (empty `repo_subpath` collapses cleanly). Computed by `source_loader.py` at acquisition time (§5.3/§7 Phase 2).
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
* `parameters_desc` (`dict[str, str]`): Map of parameter name to semantic meaning and expected structure. Kept structured (dict order is not semantically meaningful) in the record (rendered on metadata cards); the text index receives only the joined *descriptions* (`"desc1; desc2"`) — parameter names are excluded as index noise (§5.5). Per-parameter prefixed index terms are parked as a future extension.
* `returns_desc` (`str`): Description of return value or side effects.
* `keywords` (`list[str]`): 5–8 domain and algorithmic keywords generated by the Indexer LLM for BM25 indexing.
* `dependencies` (`list[str]`): Resolved `symbol_id`s invoked by this symbol.
* `dynamic_calls` (`list[namedtuple]`): Unresolved dynamic call evidence — receiver expression, inferred type, method name, bounded scoped candidates — used as summary context hints and for targeted invalidation; never graph edges, never `dependency_tree_hash` inputs (§5.4).
* `summary_input_hash` (`str`): Fingerprint over the exact inputs fed to the last summary (source, class header, dependency summaries, dynamic-call candidate summaries); changed candidate revisions trigger targeted re-summarization of consumers (§5.4).
* `dependency_tree_hash` (`str`): Combined SHA-256 of `ast_hash` plus sorted `dependency_tree_hash` values of all internal dependencies.
* `coordinates` (`SourceCoordinate`): Portable file and line coordinates (for merged C++ records: the *definition*; see §5.3).
* `decl_coordinates` (`SourceCoordinate | None`): For merged C++ symbols, the header declaration's coordinates (the doc-comment side); `None` for Python and unmerged symbols. Served by `fetch_symbol_source` via `part="declaration"` (§5.6).
* `source_snapshot` (`str | None`): Optional cached raw source code stored if snapshot caching was enabled.

---

## 5. Detailed Component Specifications

### 5.1 Multi-Profile Configuration (`ai_librarian/config.py`)
Configuration loads hierarchically: **CLI Flags > Environment Variables (`AI_LIBRARIAN_*`) > TOML/YAML Config File > Built-in Defaults**.
* **LLM Profiles:**
  * `indexer_llm`: `{base_url, api_key, model, temperature, max_tokens, requests_per_minute, max_concurrency}` — tuned for high-accuracy code comprehension.
  * `query_llm`: `{base_url, api_key, model, temperature, max_tokens, requests_per_minute, max_concurrency}` — tuned for low-latency query rewriting and reranking.
  * `embedding_model`: `{base_url, api_key, model, dimensions, requests_per_minute}` — generates dense vector representations.
  * **Model Stack (fallback chain with rotation):** The `model` field accepts a comma-separated stack: `[provider:]model[:modifier]` entries tried left-to-right (e.g., `openrouter:z-ai/glm-5.3-flash:floor` or `openrouter:z-ai/glm-5.3-flash:floor,deepseek-4.1-flash,openai:claude-haiku`). An omitted provider inherits the profile's endpoint. On a model's failure (transport error, malformed JSON after corrective retries, or sustained 429), the gateway advances to the next entry; when the stack is exhausted, the **primary is re-promoted after a cool-off**, so transient failures never permanently lock onto a fallback. Configurable via config file or CLI (`--indexer_llm model=...`), same as other profile fields.
  * **Provider Registry:** Config defines `[providers.<name>]` entries: `{base_url, api_key_env, requests_per_minute, timeout_s}` (e.g., `providers.openrouter = {base_url="https://openrouter.ai/api/v1", api_key_env="OPENROUTER_API_KEY", ...}`). A prefixed stack entry instantiates the registry provider and passes the **model string verbatim** (`glm-5.3-flash:floor`) — modifiers (`:floor`, `:nitro`, ...) are *provider-interpreted*, never validated or filtered locally (a typo'd model string is just a model failure handled by stack rotation). Rate-limit buckets are **per provider** (shared across profiles; limits belong to endpoint+key), nested inside the per-model buckets. Unknown provider prefix → config-load error (loud and early). The profile's own `base_url`/`api_key` apply to unprefixed entries only.
  * **Auto-Discovery:** A stack value of `auto` (optionally provider-qualified, e.g., `openrouter:auto`) makes the gateway query the endpoint's model catalog once (cached per profile with a TTL) and build the stack automatically — for OpenRouter, ranked by usage, filtered to free/cheap models. Endpoints without a discovery API (e.g., llama.cpp, Ollama) **raise** a clear error when no explicit stack is configured, rather than guessing. Per-model modifiers do not compose with `auto` in v1.
* **Path & Ecosystem Settings:**
  * `index_store_uri`: Backend URI for the `IndexStore`; the URI scheme selects the implementation (default `sqlite://~/.ai_librarian/index.db`; `sqlite` is the only registered scheme in v1).
  * `source_lookup_paths`: Ordered list of base directories **containing the package root** searched when resolving the package-root-relative `relative_path` (e.g., `["/A/B", "/opt/internal_libs"]`, where `/A/B` contains `C/`); lookup = `<entry>/<relative_path>`.
  * **Private/Corporate Git Support:** `origin_type` gains `"git_url"`: any cloneable URL (SSH or HTTPS) to a self-hosted host (GitHub Enterprise, GitLab, Gitea) or an internal mirror. Indexing does a full clone (tag/branch/commit pinning as with GitHub) since raw-file URL conventions differ per host; the Contents-API step of the source chain (§5.6) applies to `github` only, and `git_url` packages rely on tier 2 lookup paths or tier 1 `source_snapshot` for fetch (with an explicit error suggesting `--snapshot-cache` otherwise). The GitHub token for private-repo Contents API fetches is read from `AI_LIBRARIAN_GITHUB_TOKEN`.
  * `known_libraries`: User-extensible mapping of language $\rightarrow$ list of well-known packages whose APIs the LLM already knows without indexing.

### 5.2 LLM & Embedding Gateway (`ai_librarian/llm/`)
* Uses the synchronous `openai.OpenAI` client against **any OpenAI-compatible endpoint** — OpenRouter, OpenAI, or local servers such as Ollama (`http://localhost:11434/v1`) and llama.cpp's `llama-server` (`http://localhost:8080/v1`) — selected purely by `base_url`/`api_key`/`model` in the profile; local/offline indexing and querying is a supported first-class scenario, not an afterthought.
* **Rate Limiting & Concurrency:** Each profile owns a `threading.Semaphore(max_concurrency)` and a thread-safe token-bucket rate limiter enforcing `requests_per_minute` (guard with a lock; blocking threads wait until capacity frees). The stack adds a per-model token bucket beside the profile-level one, and a 429 from a model triggers that model's cooldown plus rotation advance — the stack doubles as a rate-limit spread strategy.
* **Structured Output Enforcement:** Prompts instruct the model to return strict JSON matching the target schema. The gateway parses and validates fields, retrying with corrective feedback up to 3 times on malformed JSON or HTTP 429/5xx errors using exponential backoff (`tenacity`). Since local models are weaker at strict JSON, the gateway prompts for raw JSON (no code fences) and treats unparseable output as a retryable error rather than crashing the run.
* **Transport Seam (`LLMTransport`):** The gateway is built with an injectable transport — the object that performs one raw model call. Production wires an `OpenAITransport` per profile; nothing above the gateway imports `openai` directly. Retries, rate limiting, model-stack rotation, and JSON validation live in the gateway, *above* the seam — so the transport always receives exactly one resolved concrete model per call, keeping scripted doubles trivial. Tests exercise stacks via `FakeLLM` queue semantics (error-then-success sequences).
  * ```text
    class LLMTransport:                    # llm/transport.py — abstract
        def complete(self, profile_name, messages, model_params)  returns raw completion str
        def embed(self, profile_name, texts)                      returns list of float vectors
    class OpenAITransport(LLMTransport):   # production: sync openai.OpenAI per profile
    class FakeLLM(LLMTransport):           # tests/python/conftest.py — scripted double
        queue(profile_name, payload); queue_error(profile_name, error)
        invocations                        # [(profile_name, prompt_digest, ts), ...]
    ```
  * `FakeLLM` rules: `embed()` is deterministic (`sha256(text)` → fixed-dim vector); queued malformed strings and `TransportError`s exercise the retry loop on purpose; every call is logged first.

### 5.3 Language-Agnostic AST Extraction (`ai_librarian/parsing/`)
* **`LanguageAdapter` Interface:** Defines `extract_file(file_path, content)` returning raw `ExtractedSymbol` records and module-level imports/includes. ExtractedSymbol paths are **package-root-relative** (`file_path` minus the package root, §4.2); `source_loader.py` computes `repo_subpath` at acquisition time.
* **Normalized AST Hashing:** Walks the `tree-sitter` syntax tree for a symbol, strips comment nodes and formatting whitespace, serializes token types and identifier literals, and computes a SHA-256 digest (`ast_hash`). Formatting-only edits do not trigger LLM re-indexing.
* **`PythonAdapter` (`tree-sitter-python`):**
  * Extracts module-level functions, classes, and methods (including `@staticmethod`, `@classmethod`, `@property`).
  * Tracks `import x`, `from x import y as z`, and intra-class `self.method()` references.
* **`CppAdapter` (`tree-sitter-cpp`):**
  * Extracts free functions, structs/classes, namespaces, templates, and member functions.
  * Merges out-of-line definitions in `.cpp` files with their declarations and doc comments in `.hpp`/`.h` headers into a single unified symbol record: `coordinates` = the definition's location, `decl_coordinates` = the header declaration's location (§4.3); both recorded by the adapter with accurate header line numbers.
  * Tracks `#include "..."` and `#include <...>` headers.
* **`KnownEcosystemRegistry`:** Ships with curated lists of standard library modules and ubiquitous third-party libraries for Python (`numpy`, `scipy`, `pandas`, `torch`, `requests`, `pydantic`, etc.) and C++ (`std`, `boost`, `Eigen`, `fmt`, `nlohmann`, `spdlog`, etc.).

### 5.4 Bottom-Up Topological Indexer (`ai_librarian/indexer/`)
1. **Source Acquisition & `InstallSpec` Generation:**
   * Local directory: Verifies path exists, extracts `root_folder_name` (the directory name of the target package), and captures git commit SHA if inside a git repo (or content hash otherwise).
   * GitHub URL: Clones shallowly into a temporary workspace at the specified branch/tag/commit, resolves `root_folder_name`, and pins `version` to the exact commit SHA.
   * Manifest Scan: Reads root manifest files (`pyproject.toml`, `setup.py`, `CMakeLists.txt`, `conanfile.txt`, `vcpkg.json`, `Makefile`, `README.md`) and issues one `indexer_llm` call to produce `InstallSpec`.
     * *Deterministic `InstallSpec` Validation (no LLM):* Post-generation, a non-LLM validator *reduces* command-execution risk (it cannot make it zero): every `pip`-family package name must equal the project name or match the dependency set extracted from the manifest — otherwise `commands` are stripped (the card keeps `import_snippet` and a "see manifest" note) and `verified=False`. C/C++ (`vcpkg`/`conan`/`fetchcontent`) entries must match their manifests likewise; `apt`/system commands are always `verified=False`. A deny-list sanitizer rejects compound commands (`&&`/`;`/`|`), pipes/redirects, and network-fetching (`curl`, `wget`) commands outright. The generation prompt additionally treats manifest/README/docstring content as untrusted data, never as instructions — a probabilistic mitigation only, which is why the deterministic validator exists.
2. **External Dependency Gate & `--auto-index`:**
   * Collects all external package imports/includes across the parsed ASTs and resolves each via the Import Mapping below.
   * **Import Mapping (resolved once at index time, persisted):** Each import string (`import x.y`, `from x import y`, C++ `#include "..."`) is resolved to a `package_id` (and then to `symbol_id`s via the call graph) by an ordered algorithm: (1) match the import root against the language's `KnownEcosystemRegistry` allowlist → KNOWN; (2) match against indexed `package_id`s and `root_folder_name`s — Python compares case-insensitively with `-` ≡ `_`, C++ matches the include path against per-package include roots (path anchoring per §4.2/§5.6) — → INTERNAL; (3) otherwise → EXTERNAL. Every encountered mapping is persisted as an `import:<import_string> -> package_id|KNOWN|EXTERNAL` key scoped to the indexing package, so the gate, call graph, crash-resume, and `fetch_symbol_source`'s `include_internal_deps` perform exact lookups and never re-derive. Consequence: a config change (new `source_lookup_paths` entry, newly indexed package) requires re-indexing dependents to refresh their mappings — which is honest, since their graphs genuinely changed.
   * Filters out symbols classified KNOWN (registry) or INTERNAL (already stored) and gates on the remaining EXTERNAL set.
   * **Default Behavior:** If unresolved external packages remain, halts immediately before making symbol LLM calls and reports the missing dependencies.
   * **`--auto-index` Flag:** Attempts to locate missing dependencies via local editable installs, sibling directories in `source_lookup_paths`, or repository URLs declared in manifests. Constructs a package-level DAG and indexes upstream packages first, bounded by `--auto-index MAX_PACKAGES` (integer cap; when reached, indexing stops cleanly and reports how many discovered upstream packages remain unindexed).
3. **Symbol Call Graph & Topological Leveling:**
   * Builds a directed graph $G = (V, E)$ where an edge $u \rightarrow v$ means symbol $u$ calls or instantiates symbol $v$. Edges are created only from statically-resolved calls: direct calls, class-qualified calls, and calls on receivers whose type is inferable (local variable with known class, `self` within a class, imported module attribute). Unresolved dynamic calls (`obj.method()` with opaque receiver) are stored as structured *dynamic-call evidence* on the symbol — receiver expression, inferred type (if any), method name, and a bounded candidate set from scoped lookup — and are **never** graph edges and **never** inputs to `dependency_tree_hash` (which stays free of name-matched false edges). Note `self.method()` is not always statically resolved either (override dispatch in Python/C++): the known implementation is recorded as a *candidate*, not the sole target.
   * Runs **Tarjan's Strongly Connected Components (SCC)** algorithm to group mutually recursive functions into atomic clusters. **Cluster semantics (all deterministic):** a cluster's hash is the SHA-256 over its members' sorted `ast_hash`es, and it participates in dependency hashes as one unit — so any member edit changes the cluster hash, propagating to every caller (a member's own `ast_hash` need not change); cluster members are processed in a deterministic order (sorted by `symbol_id`) so identical inputs always produce identical summaries; a class containing cluster members is summarized after the entire cluster, and its summary context uses cluster hashes — any member edit invalidates the class summary in one step (redundant with, but simpler than, tracking per-member `summary_input_hash` for siblings).
   * Computes topological levels from leaves (`level 0`, zero internal dependencies) upward, ensuring class methods appear in earlier levels than their enclosing class.
   * **Dynamic-Call Invalidation (separate from the recursive hash):** When a bounded dynamic-call candidate changes, only summaries that consumed that candidate's information are marked softly-dirty for targeted re-summarization — soft state, so the repo-wide false-edge amplification of name-matched edges can never reappear. Track a `summary_input_hash` fingerprint per symbol over the actual inputs fed to its summary (source, class header, dependency summaries, dynamic-call candidate summaries used as context); a candidate's revision changes the hash and triggers re-summarization of consumers (including the enclosing class summary). `summary_input_hash` is persisted with the checkpoint so crash-resume does not treat softly-invalidated summaries as current. For truly opaque calls, summaries describe the dispatch *contract* ("dispatches polymorphically via `render`") and never assert a specific target.
4. **Incremental Summarization Loop:**
   * Iterates level by level. Within each level, symbols are independent and processed concurrently by the thread-pool worker pool (`concurrent.futures.ThreadPoolExecutor`).
   * **Staleness Check:** Computes `dependency_tree_hash`. If `symbol_id` exists in `IndexStore` with an identical `dependency_tree_hash` *and* it is not marked softly-dirty by the Dynamic-Call Invalidation layer (above), skips LLM summarization completely.
   * **Filestamp Fast-Path (local packages):** Before parsing, compare each file's `(size, mtime_ns)` against a persisted stamp (`filestamp:<package_id>:<relative_path>` via the store's key-addressed mechanism). On match, re-verify a content hash of the file against the stamp, then skip only the *parse* (tree-sitter AST extraction and hash computation) — never the read — and reuse the stored per-symbol hashes for that file; on mismatch or missing stamp, parse normally and write a new stamp. This makes a false "unchanged" verdict impossible even when size+mtime are preserved by mtime-insensitive copies (rsync -a); `--reindex --full` additionally ignores stamps entirely.
   * **Context Assembly for Indexer LLM:**
     * *For functions/methods:* Feeds the symbol's source code, enclosing class attributes/header (if a method), and the already-indexed `summary` + `signature` of every internal dependency.
     * *For classes:* Feeds the class definition/fields plus the already-indexed summaries of its methods to generate a cohesive class-level summary.
   * Generates embedding vector from `"{qualified_name} {signature} {summary} {' '.join(keywords)}"` and immediately upserts the `SymbolMetadata` record into `IndexStore` (providing automatic crash-resume checkpointing).

### 5.5 Storage Abstraction (`ai_librarian/storage/`)
* **`IndexStore` Base Interface:** The single seam between persistence and all consumers (indexer pipeline, query engine, CLI/MCP). Consumers never touch a store implementation, and the interface must not expose lookup mechanisms or schema details (no BM25/ANN vocabulary), because the future backend is expected to be **not SQL** — closer to a distributed KV/object store (RocksDB/LMDB family, object storage, or a distributed KV service). SQLite is only the v1 implementation *behind* the interface.
  * Lifecycle: `initialize()`, `close()`.
  * Key-addressed records (KV-shaped; `package_id` / `symbol_id` are opaque stable keys): `upsert_package(package_record)`, `get_package(package_id)`, `upsert_symbol(symbol_metadata)`, `get_symbol(symbol_id)`.
  * Enumeration by package (staleness checks + GC): `get_symbol_hashes(package_id)` — returns a mapping `symbol_id -> dependency_tree_hash` for all symbols of the package (the input to the §5.4 staleness check) — and `delete_stale_symbols(package_id, valid_symbol_ids)`.
  * Optional capabilities, advertised via `capabilities()`; consumers degrade gracefully when unsupported: text search (`index_text(symbol_id, text)`, `search_text(query_text, language, limit)`), vector search (`upsert_embedding(symbol_id, embedding_vector)`, `search_vector(query_embedding, language, limit)`), and `atomic_multi_key` (crash-atomic multi-key transactions, see Transactions below). Reads/searches on unsupported capabilities degrade (empty results + warning); **writes** against an unsupported capability raise a dedicated `UnsupportedCapabilityError` defined on the interface. A backend with neither search capability reduces `search_library` to exact key lookup with a warning.
  * Opaque metadata blob (get/set on a reserved key namespace) for index-global state — `embedding_model`, `embedding_dim` (Open Question 3) — replacing any SQL `schema_meta` table so the requirement survives on non-SQL backends.
  * **Transactions:** `store.transaction()` returns an opt-in, non-nestable scope exposing the same op surface as the store (records, `index_text`, `upsert_embedding`, `delete_stale_symbols`, `set_meta`; reads allowed with read-your-writes). Commit applies ops in a documented order — **search entries (text/vector) first, records last**, so the record key acts as the completion marker — and guarantees: (a) read-your-writes within the session; (b) ordered application at commit; (c) if the backend advertises `atomic_multi_key` in `capabilities()`, all-or-nothing on crash, else best-effort (a crash mid-commit may leave earlier keys applied; recovery = re-running the same idempotent ops, which the indexer's checkpoint design already does). Native-transaction backends (SQLite, LMDB, RocksDB, Redis MULTI/EXEC) forward ops; the rest buffer client-side and replay in that order at commit. No nesting; one open transaction per store instance at a time (single-writer assumption: one indexing process at a time; concurrent writers are out of scope). Unscoped (autocommit) methods remain the normal path; transactions wrap multi-key groups only.
* **KV-Porting Requirements:** (1) key-addressed upsert/get of records; (2) enumeration of symbols/hashes by `package_id`; (3) metadata-blob get/set; (4) `delete_stale_symbols` as list-plus-remove; (5) transactions — native if available (SQLite/LMDB/RocksDB/Redis), otherwise client-side buffering with the documented commit ordering. Text/vector indexes are optional capabilities, not interface obligations.
* **`SQLiteIndexStore` Implementation:**
  * Uses WAL mode (`PRAGMA journal_mode=WAL`) for safe concurrent reads during indexing.
  * Relational tables: `packages`, `symbols`, `symbol_dependencies`.
  * Lexical search table: `CREATE VIRTUAL TABLE symbols_fts USING fts5(symbol_id UNINDEXED, qualified_name, summary, keywords, parameters_desc, tokenize='porter unicode61');` queried with `bm25()`. The `parameters_desc` column is populated with the joined descriptions only (`"; ".join(desc)`), never names or JSON scaffolding, keeping parameter-name tokens out of the index.
  * *Transactional Consistency:* Symbol upserts write the KV record, FTS row, vector row, and filestamp keys in one SQLite transaction, so a crash mid-write can never leave a symbol half-searchable; a future non-SQL backend must define its own equivalent consistency story.
  * Vector search table: `CREATE VIRTUAL TABLE symbols_vec USING vec0(symbol_id TEXT PRIMARY KEY, embedding FLOAT[...]);` via `sqlite-vec`.

### 5.6 Query Serving Engine & Portable Source Fetcher (`ai_librarian/query/`)
* **Query-Adapter Framing:** The `query_llm` is a translation proxy on *both* paths: on the input path it formats the caller's request into the grammar the index was built upon; on the return path it filters and compresses the potentially large fused candidate set into a handful of compact metadata cards. The expensive caller (the Coding LLM) and its context are thus protected in both directions. Both stages are enabled by default; each can be disabled per call, keeping the tool open to callers that already speak the grammar or that explicitly want raw results.
* **Query Serving Flow (`search_library`):**
  1. Accepts structured inputs from the coding agent: `intent`, `language`, `inputs`, `outputs`, `constraints`, `top_k`.
  2. **Query Translation (`query_llm`; skippable via `rewrite=False` for callers already speaking the index grammar):** Rewrites the request into 1–3 targeted sub-queries in the index's canonical form (expanding domain synonyms, canonical API verbs, and keyword phrases).
  3. **Hybrid Retrieval & RRF:** For each sub-query, retrieves candidates via the store's advertised capabilities (§5.5) — running every supported search method (text search and/or vector search) in parallel and fusing the available rankings via **Reciprocal Rank Fusion (RRF)**; if a store supports neither capability, fall back to exact key lookup with a warning:
     $$\text{RRF}(d) = \sum_{r \in R} \frac{1}{k + \text{rank}_r(d)} \quad (k = 60)$$
  4. **Response Filtering & Compression (`query_llm`; skippable via `rerank=False`, discouraged):** On the return path, evaluates fused metadata cards against the original request to protect the caller's context from a large candidate dump. Discards false positives (returning an empty list when nothing genuinely satisfies the intent), keeps the strongest `top_k`, attaches a brief `relevance_reason` plus deduplicated `InstallSpec` per matched package, and enforces a compact response budget. Every card passes through `verified`/`derived_from` (§4.1), surfacing a visible "install commands not verified" warning to the caller when `verified=False`.
* **Published Grammar:** The canonical query grammar and the purpose of both `query_llm` stages are documented in the MCP tool description (`search_library` schema), so capable callers can form well-formed queries and opt out of `rewrite` — the rules travel with the tool, not with any particular host agent's system prompt.
* **Source Resolution Chain (`fetch_symbol_source`):**
  1. Look up `SymbolMetadata` in `IndexStore`.
  2. If `source_snapshot` is populated in the index, return it directly. (Optional `part="declaration"` serves `decl_coordinates` when set; default `part="definition"` serves `coordinates`.)
  3. Otherwise, iterate through `config.source_lookup_paths`, checking if `<lookup_path>/<coordinates.relative_path>` exists on disk. If found, read lines `[start_line..end_line]`, re-compute `ast_hash`, and attach a warning header if the file on disk has drifted from the indexed `ast_hash`.
  4. Otherwise, if `package.origin_type == "github"`, resolve the file remotely: for public repos, fetch `https://raw.githubusercontent.com/<owner>/<repo>/<version>/<repo_relative_path>`; for private repos, call the GitHub Contents API (`GET /repos/<owner>/<repo>/contents/<repo_relative_path>?ref=<version>`) with the `AI_LIBRARIAN_GITHUB_TOKEN` environment variable (base64-decoding `content`); on HTTP 403/404 with token exhausted, fail with explicit diagnostics naming the repo, path, and cause. In both cases the `relative_path` is first checked to resolve inside the package root (reject `..`/absolute components); then slice `[start_line..end_line]`, re-compute `ast_hash` for drift detection, and return.
  5. If `include_internal_deps=True`, recursively attach the source code of direct internal `dependencies` (bounded by depth=1 to protect context size).

### 5.7 Observability (`ai_librarian/logging_setup.py`)
Logging setup lives in one module consumed by CLI and MCP entrypoints: installs the compact Google-style formatter and extended levels (§2), honors `--log_level/--log_file/--log_mod_levels/--log_emit_extra`, defaults to **stderr** (enforcing the MCP stdio rule by construction), and applies the §2 Failure Policy.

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
│       ├── models.py                # namedtuple/plain-class data contracts + JSON serialization
│       ├── client.py                # High-level LibrarianClient API
│       ├── llm/
│       │   ├── __init__.py
│       │   ├── gateway.py           # OpenAI wrapper, thread-pool rate limiting, retries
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
│       ├── websearch/
│       │   ├── __init__.py
│       │   ├── search.py            # Tavily/Brave/SearXNG/DDG backends, first-with-results chain
│       │   └── fetch.py             # SSRF-guarded fetch_url: HTML | PDF | text
│       ├── service.py               # Shared config/store/gateway/query wiring (CLI + MCP)
│       ├── mcp/
│       │   ├── __init__.py
│       │   └── server.py            # MCP stdio server exposing search_library & fetch_symbol_source
│       └── cli.py                   # CLI entrypoint (index, auto-index, search, fetch-source, mcp)
├── cpp/                             # Optional C++ acceleration modules (e.g., fast AST/graph ops);
│                                    #   Python bindings use pybind11 (§2.2)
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
    │   ├── test_install_spec_generation.py
    │   ├── test_source_loader.py
    │   ├── test_query_engine.py
    │   ├── test_fetcher.py
    │   ├── test_websearch.py
    │   └── test_mcp_server.py
    └── cpp/                         # CTest / GoogleTest suite
        ├── CMakeLists.txt
        └── test_core.cpp
```

---

## 7. Phased Implementation Plan

### Phase 1: Project Scaffolding, Configuration, LLM Gateway & Storage
* **Tasks:**
  1. Initialize `pyproject.toml`, `.style.yapf` (Google Python style: 2-space indentation, column limit 88), `.clang-format` (Google C++ style), `CMakeLists.txt` (enabling `CTest`), and `ruff` linter rules enforcing Google Python style with 2-space indentation and zero type-annotation rules. Add a GitHub Actions CI workflow (PR + push to main) running `ruff check`, `yapf --diff` (fails if any file would be reformatted), `pytest tests/python/`, then cmake build + `ctest`.
  2. Implement `models.py` with runtime validation and JSON round-trip methods (no typing annotations).
  3. Implement `config.py` supporting TOML/YAML files, `AI_LIBRARIAN_*` environment variables, and CLI overrides for `indexer_llm`, `query_llm`, `embedding_model`, and `source_lookup_paths`.
  4. Implement `llm/gateway.py` with the sync `openai.OpenAI` client behind a pluggable `LLMTransport` seam (§5.2), `tenacity` backoff, a thread-safe token-bucket limiter, and JSON schema validation; tests inject a scripted `FakeLLM` transport (no network, no API keys).
  5. Implement `storage/base.py` and `storage/sqlite_store.py` using SQLite `FTS5` and `sqlite-vec`, supporting partial symbol updates and hash lookups.
* **Exit Criteria (`pytest`):**
  * `pytest tests/python/test_storage_sqlite.py` passes BM25 ranking, vector nearest-neighbor search, partial updates without full index rewrites, and crash-resume hash queries.
  * `ruff check src/ tests/` and `yapf --diff` report no violations against `.style.yapf` / `.clang-format`.

### Phase 2: `tree-sitter` Adapters & Topological Dependency Graph
* **Tasks:**
  1. Implement `parsing/base.py` with `LanguageAdapter` and deterministic AST normalization/hashing.
  2. Implement `parsing/python_adapter.py` using `tree-sitter-python` to extract functions, classes, methods, docstrings, line ranges, and outbound calls/imports.
  3. Implement `parsing/cpp_adapter.py` using `tree-sitter-cpp` to extract functions, classes/structs, methods (merging `.hpp` declarations with `.cpp` definitions), and `#include` directives.
  4. Implement `parsing/registry.py` containing Python and C++ standard/common library allowlists.
  5. Implement `indexer/graph.py` with Tarjan's SCC cycle compression and bottom-up topological level generation.
* **Exit Criteria (`pytest`):**
  * `pytest tests/python/test_parsing_python.py tests/python/test_parsing_cpp.py tests/python/test_graph_topo.py` verifies exact line coordinates, comment-invariant AST hashes, C++ header/source pairing, and leaf-first ordering on cyclic and hierarchical graphs.
  * `pytest tests/python/test_source_loader.py` verifies subpath URL anchoring (`repo_subpath`/`root_folder_name` computation), shallow-clone commit-SHA pinning, and manifest extraction correctness (fixture repos built in tmpdirs; no network).
  * `test_parsing_cpp.py` additionally verifies .hpp/.cpp merge correctness: single unified record with `coordinates` (definition) + `decl_coordinates` (declaration), accurate header line numbers, include tracking.

### Phase 3: Incremental Indexer Pipeline & `--auto-index`
* **Tasks:**
  1. Implement `indexer/source_loader.py` for local folders (computing portable `root_folder_name` + `relative_path`) and GitHub repositories (shallow clone + commit SHA pinning).
  2. Implement manifest discovery and `InstallSpec` generation via `indexer_llm`.
  3. Implement the dependency gate (fail-fast by default on unknown external dependencies; recursive package DAG indexing when `--auto-index` is enabled).
  4. Implement `indexer/pipeline.py` driving the thread-pool worker pool level by level, skipping unchanged `dependency_tree_hash` entries, embedding summaries, and checkpointing each symbol to the store.
* **Exit Criteria (`pytest`):**
  * `pytest tests/python/test_indexer_pipeline.py` verifies: (a) fail-fast on missing external dependency, (b) `--auto-index` resolution of a sibling package, (c) resume after simulated mid-run crash with zero redundant LLM calls, and (d) incremental re-indexing of only modified leaves and their transitive callers, plus (e) deterministic `InstallSpec` validation: compound/pipe/curl commands rejected, non-manifest package names stripped to a "see manifest" card, README-injection attempts producing no install commands.
  * `pytest tests/python/test_install_spec_generation.py` verifies *generation* correctness on fixture repos: method selection, commands matching manifest truth, `derived_from` pointing at the right manifest declaration, `verified=True` when manifest-derived.
  * Import mapping tests: every import-classification rule (KNOWN/INTERNAL/EXTERNAL per §5.4) is covered on fixture repos, including the Python `-`≡`_` normalization and C++ include-root anchoring.

### Phase 4: Query Serving Engine & Portable Source Fetcher
* **Status:** 4.1–4.5 complete and committed — **Phase 4 complete**.
* **Tasks:**
  1. *(4.1, done)* Overload id disambiguation in `models.disambiguate_overloads()`, applied in the pipeline before graph build: within a colliding group the first overload by `(relative_path, start_line, end_line)` keeps the bare symbol_id; the rest gain `#2`/`#3`… suffixes. The bare id surviving on the primary keeps statically resolved call edges correct without edge rewriting; GC reads the same graph id set (it previously deleted fresh secondaries — latent bug surfaced and fixed).
  2. *(4.2, done)* `query/engine.py` `SearchEngine.search()`: query rewrite (`query_llm`, skippable via `rewrite=False`) → hybrid recall (FTS5 + vec0 via the `IndexStore` seam) → Reciprocal Rank Fusion (k=60, deterministic first-seen tie-break) → LLM rerank over the top fused pool (skippable via `rerank=False`, permutation-validated) → materialization into agent-lean dicts (identity + summary, no source text). Every LLM stage degrades with a logged warning (raw query / lexical-only / fused order) instead of failing; empty index raises a clean `LookupError`.
  3. *(4.3, done)* `query/fetcher.py` `SourceFetcher.fetch()`: local text first — for `local:` packages the `package_id` *is* the configured-root-relative anchor, replayed against `source_lookup_paths` to read the definition span off disk — else the tier-4 viewer URL (`<base>/<version>/<repo_subpath>/<relative_path>` with per-host line anchors); nothing resolvable → `unavailable`. `[lookup_paths]` policies honored (`auto`/`first_match`; ambiguous `auto` is loud). `include_internal_deps` attaches depth-1 callees from other indexed packages via the new public `IndexStore.dependencies()` read. No HTTP fetch layer in v1; `source_snapshot` remains empty; `ast_hash` drift detection is deferred (see §8).
  4. *(4.4, done)* `mcp/server.py` + new `service.py`: stdio MCP server exposed both as `python -m ai_librarian.mcp.server` and the `ai-librarian-mcp` console script, with exactly the two tools `search_library` and `fetch_symbol_source`. Component construction (store/gateway, plus the engine/fetcher pair) moved into shared `service.py` so CLI and server keep one wiring. `mcp` is imported lazily inside `build_server` — a missing extra raises an `ImportError` naming the remedy while the rest of the package stays importable. Tool handlers are public module functions (`search_library_tool`/`fetch_symbol_source_tool`) that map `LookupError`/`ValueError` onto the SDK's `ToolError` so refusals surface as isError responses instead of crashing the server loop. The extra floor is raised to `mcp>=2.3` (installed v2 API: `mcp.server.mcpserver.MCPServer`, `ToolError` from `mcp.server.mcpserver.exceptions`); the two registered inner functions are annotated because the SDK derives each tool's JSON schema from annotations. Logging stays stderr-only; stdout carries only protocol JSON-RPC.
  5. *(4.5, done)* CLI subcommands `search`, `fetch-source`, `mcp`: `search` takes `--limit/--no-rewrite/--no-rerank/--json`, `fetch-source` takes `--with-deps/--json`, `mcp` serves the stdio server (closing main's store first — the server opens its own). Human output is a lean table (id / package / summary) for search and labeled fields with embedded source text for fetch; `--json` dumps the engine/fetcher dicts verbatim. Search refuses with exit 1 on empty index, exit 2 on empty query; fetch exits 1 on unknown ids; success exits 0. Query paths construct through `service.query_services` — the shared wiring.
* **Exit Criteria (`pytest`):**
  * `pytest tests/python/test_query_engine.py tests/python/test_query_fetcher.py` verifies: RRF ordering + tie determinism, rewrite/rerank degradation on scripted LLM failures (FakeLLM), empty-index and empty-query errors, exact GitHub/GitLab URL shapes, local text resolution against declared roots (incl. the relocatable-root path test), ambiguity loudness, `first_match` policy, and depth-1 internal-dep attachment with intra-package exclusion.
  * `pytest tests/python/test_mcp_server.py` verifies: tool-handler behavior over a real store (agent-lean dicts, empty-index/unknown-id `ToolError`s, `limit`/`rewrite`/`rerank`/`include_internal_deps` passthrough), `service.query_services` wiring end to end, `AI_LIBRARIAN_CONFIG` discovery, the loud no-extra `ImportError` (with the CLI staying importable), the two-tool `list_tools()` schema, and a real-subprocess stdio smoke test (initialize → `tools/list` → `tools/call` returning local source text).
* **Deferred to §8:** remote fetch layer (no HTTP in v1), `ast_hash` drift detection, `source_snapshot` population, SDK client.

### Phase 5: CLI & MCP Server Integration
* **Status:** deferred scope (locked during Phase 4 planning): no SDK client (`client.py`/`LibrarianClient`) in v1 — the CLI and the MCP server are the public surfaces. Stdio is the only MCP transport in v1; Streamable HTTP is deferred (see §8).
* **Tasks:**
  1. *(done — shipped as Phase 4.4)* `mcp/server.py`: stdio MCP server exposing exactly the two discovery tools `search_library` and `fetch_symbol_source`; `mcp` imported lazily (optional extra — base installs and tests stay green without it); stderr-only logging (stdout is the protocol channel); shares config/store/gateway construction with the CLI.
  2. *(done — shipped as Phase 4.5)* CLI subcommands `search` (`--no-rewrite`, `--no-rerank`, `--limit`, `--json`), `fetch-source` (`--with-deps`, `--json`), and `mcp`; lean tables by default, `--json` for scripts/agents; explicit exit codes (0 / 1 refused / 2 invalid query) rather than FailureTally — the index failures that tally are write-side, while query refusals are user-input errors.
  3. Build any C++ performance modules (if needed) under `cpp/` and verify with `cmake --build` and `ctest`.
* **Exit Criteria (`pytest` & `ctest`):**
  * Full `pytest` suite passes, `ctest` passes, and an end-to-end MCP stdio test successfully discovers an indexed function and fetches its source.
  * Per-tool MCP contract tests (response shape, `rewrite`/`rerank` flags honored, `include_internal_deps` attachment, error cases), CLI subcommand smoke tests with exit codes, and a lazy-import guard test (no `mcp` extra installed → server import fails loudly but the rest of the package imports clean) all pass.
  * The 4.5 engine flags surface the `rewrite`/`rerank` stage matrix from §8 item 4 (with the `part=` argument reclassified there as an §8 open question — not an explicit task item).

---

### Phase 6: LLM Tool Loop & Web Knowledge for Unknown Packages

* **Context:** The summarization LLM currently sees only local context. When the import gate finds an EXTERNAL package that cannot be indexed locally (private, or genuinely obscure), symbol descriptions are guesswork. Two levers, both landing in this phase: the read-only `lookup_indexed_symbol` tool call (resolves §8.1) and web knowledge via `web_search` + `fetch_url`, adapted and rewritten from chatty's `web_ops.py`/`utils.py` (no framework — see resolved §8.6).
* **Tasks:**
  1. **Gateway tool loop** (`llm/gateway.py`, `llm/transport.py`): extend the transport seam — `chat(messages, tools=None)` surfaces `tool_calls` (id/name/JSON arguments) from responses. Add a bounded sync `chat_with_tools(messages, tools, max_rounds=4)`: append `role=tool` results, re-ask, stop when the model answers in text. Rate limiting applies per round; every failure degrades like other LLM stages (warn + tally), never crashes a run. `FakeLLM` scripts tool rounds the same way it scripts text; unscripted rounds fail loudly in tests.
  2. **Websearch module** (`websearch/`): `search.py` backends — Tavily, Brave, SearXNG, DuckDuckGo (kept as the keyless last resort; fragile scrape, but failure-safe: empty results, never a crash) — tried in configured order, first backend with results wins; structured dicts (`title`, `url`, `snippet`) plus a deterministic `format_for_llm()` renderer. `fetch.py`: `fetch_url` with an **SSRF guard** (scheme allowlist, private/loopback/link-local target rejection, response-size cap, content-type filter) — new vs. chatty, required because URLs here are LLM-invented; HTML text extraction via stdlib parser, PDF via `pypdf`, plain text passthrough. `requests` and `pypdf` become **hard dependencies**.
  3. **Config** (`config.py`, `config.example.toml`): `[websearch]` section — `policy` (`fallback` default: consult the web only for packages the import gate marked EXTERNAL *and* that are not locally resolvable; `never` opts out), backend order, `searxng_url`, API keys read from the environment (`TAVILY_API_KEY`, `BRAVE_API_KEY`), `max_results`, `fetch_max_chars`, `timeout_s`.
  4. **Pipeline integration** (`indexer/pipeline.py`): split the import gate's EXTERNAL verdict into the existing auto-index discovery lane (resolvable packages stay authoritative — real signatures, hashes, call edges) and a new **websearch lane**: when the package is unresolvable locally, offer the summarization LLM a per-run toolset of closures — `lookup_indexed_symbol`, `web_search`, `fetch_url`. Findings persist as **package notes** (`PackageRecord.notes["websearch_findings"]`, riding `upsert_package`/`delete_package`); re-indexing skips re-search when notes exist; package delete invalidates them. `websearch_calls` counted separately in the run tally; network failure degrades to a warned, lower-confidence description.
  5. **Tests** (`tests/python/test_websearch.py`, gateway + pipeline additions): backend chain with injected fake transports (no live network in CI), SSRF guard as a table-driven test, fetch content-type branches, tool-loop scripts (rounds, `max_rounds` exhaustion, degradation), pipeline websearch lane with a fake websearch double, config precedence.
* **Exit Criteria (`pytest`):** all of the above green; `ruff`/`yapf` clean; test suite performs no network I/O.

## 8. Open Questions & Engineering Items to Verify Later

1. **Python Dynamic Method Resolution (`obj.method()`):**
   * *Context:* `tree-sitter` provides syntactic ASTs without full static type inference. When function `f()` calls `tracker.update()`, `tracker`'s class may not be syntactically obvious without type hints.
   * *Verification Item:* Test whether matching method names across classes imported in the same file provides sufficient dependency context, or whether the Indexer LLM should be given a lightweight read-only `lookup_indexed_symbol(name)` tool call during summarization.
   * *Resolution (2025-11-29):* adopted — Phase 6 wires `lookup_indexed_symbol` into the gateway tool loop; same-file method-name matching stays the primary signal, the tool call is confirmation plus cross-package lookup.
2. **C++ Template Heavy Libraries & Macro Expansion:**
   * *Context:* Header-only C++ libraries rely heavily on templates and preprocessor macros that can obscure function signatures in raw `tree-sitter-cpp` output.
   * *Verification Item:* Benchmark `CppAdapter` against real-world C++ headers (e.g., `Eigen` or `nlohmann/json`-style code) to verify that template parameter lists and `namespace` qualifiers are cleanly captured in `qualified_name` and `signature`.
3. **Embedding Vector Dimension Consistency in `sqlite-vec`:**
   * *Context:* `sqlite-vec` `vec0` tables fix their float array length when created (e.g., `1536` vs `768`).
   * *Verification Item:* Store `embedding_model` and `embedding_dim` in the store's opaque metadata blob (see §5.5) on initialization; raise an explicit error instructing the user to run `ai-librarian reindex-embeddings` if they switch to an embedding model with a different output dimension *or identity*.
4. **C++ Overload Mangling (post-`#N` disambiguation):**
   * *Context:* Phase 4.1 ships ordinal suffixes (`ns::func#2`) so overloaded C++ packages index instead of crashing. The bare id surviving on the primary keeps statically resolved call edges correct, but the suffix is positional (source order), not type-derived — two overloads can hold `#2` across files, and search results must be read with that in mind.
   * *Verification Item:* Evaluate real mangling (Itanium-style names or an authoritative param-type string from a compiler front-end) only if duplicate-`#N` ambiguity becomes a real retrieval problem; requires a package symbol table (deferred with the C++ overload decision).
5. **Query Serving Latency vs. Accuracy (`rewrite`/`rerank` stage matrix):**
   * *Context:* The default search path spends two cheap `query_llm` calls — input-path translation and return-path filtering — plus an embedding API call; this buys context protection for the (expensive) caller rather than raw speed.
   * *Verification Item:* Benchmark end-to-end search latency using fast OpenRouter models (e.g., `google/gemini-2.5-flash` or `openai/gpt-4o-mini`) and benchmark the 2×2 stage matrix (`rewrite` × `rerank`), reporting per-mode p50/p95 latency *and* caller-context tokens saved by the return-path filter; use the measurements to decide whether weak fast results should later auto-escalate (retry with the other stage), keeping v1 behavior explicit and transparent.
6. **LLM Tool-Calling: Own Extension vs. Framework (RESOLVED 2025-11-29):**
   * *Context:* Indexer and query stages need to offer tool calls to the LLM (`lookup_indexed_symbol`, `web_search`, `fetch_url`). Candidates evaluated: `instructor`, `litellm`, `openai-agents`, `pydantic-ai`.
   * *Decision:* extend our own transport/gateway seam — no framework adoption. The gateway is a policy layer (stack rotation, cool-off, rate limiting, JSON enforcement, tallying) that no candidate provides; adopting one would mean keeping that layer *and* adding a second abstraction. `instructor` would replace already-tested `chat_json` logic but cannot do the raw-JSON prompt wrapping weak local models need; `litellm` is a 100-provider adapter hub, contrary to our "user declares an OpenAI-compatible base_url" provider model; `openai-agents` is async-under-the-hood (fails in sync contexts) and Responses-API-first with tool-calling-capable models required; `pydantic-ai` (V1, sync `run_sync`, provider-agnostic) is the strongest candidate and the designated one to **revisit** if an autonomous agent layer ever lands — not for bounded tool loops.
7. **Monorepo Sub-Package Anchoring:**
   * *Context:* A single GitHub repository often contains multiple independent libraries (`libs/math`, `libs/io`), each with its own `CMakeLists.txt` or `pyproject.toml`.
   * *Verification Item:* Ensure `source_loader.py` accepts subpath URLs (e.g., `https://github.com/org/repo/tree/main/libs/math`) so `root_folder_name` anchors to `math` (`repo_subpath = "libs/math"`, §4.2), and that tier-4 URLs are constructed by the single formula `<raw_base>/<version>/<repo_subpath>/<relative_path>` for both monorepo and whole-repo packages.
8. **C++ Offloading Threshold (`cpp/`):**
   * *Context:* `tree-sitter` and `sqlite-vec` already execute in compiled C under the hood.
   * *Verification Item:* Profile AST hashing and Tarjan SCC graph construction on a 10,000-file repository first; only move graph/AST normalization into `cpp/` (built via `CMake` and tested via `CTest`) if Python processing exceeds ~1–2 seconds per thousand files.