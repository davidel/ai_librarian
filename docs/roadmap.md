# Roadmap

Work that remains to be done in `ai_librarian`. The architecture lives
in the [README](../README.md); landed work is in the git history.

Status: everything from the original implementation plan is
implemented — the storage layer, the language parsers, the indexing
pipeline with the websearch lane, the query engine, the CLI and MCP
server, and the LLM tool loop. What follows are the verification items
the plan deferred until the system existed to measure, plus one
revisit trigger.

## Open verification items

Each item names the condition under which we act; none is a promise to
act unconditionally.

1. **C++ template-heavy libraries and macro expansion.** Header-only
   libraries rely on templates and preprocessor macros that can
   obscure function signatures in raw `tree-sitter-cpp` output.
   Benchmark the C++ parser against real-world headers (Eigen or
   nlohmann/json-style code) to verify that template parameter lists
   and `namespace` qualifiers land cleanly in `qualified_name` and
   `signature`.

2. **Embedding vector dimension consistency in `sqlite-vec`.** `vec0`
   tables fix their float array length when created (1536 vs 768).
   Store `embedding_model` and `embedding_dim` in the store's metadata
   on initialization and raise an explicit "reindex-embeddings" error
   if the user switches to a model with a different output dimension
   or identity.

3. **C++ overload mangling.** `tree-sitter-cpp` does not mangle
   overloads; the current `#N` suffix disambiguates them. Add a
   richer type/parameter string from a compiler front-end only if
   duplicate-`#N` ambiguity becomes a real retrieval problem — that
   requires a package symbol table, so it is deferred together with
   the overload decision itself.

4. **Query latency vs. accuracy (rewrite × rerank matrix).** The
   default search path spends two cheap query-LLM calls — input-path
   translation and return-path filtering — plus an embedding call;
   this buys caller-context protection rather than raw speed.
   Benchmark the 2×2 stage matrix with fast models (for example
   `google/gemini-2.5-flash` or `openai/gpt-4o-mini`), reporting
   per-mode p50/p95 latency *and* caller-context tokens saved by the
   return-path filter, then use the measurements to decide whether
   weak fast results should auto-escalate by retrying with the other
   stage. v1 behavior stays explicit and transparent either way.

5. **Monorepo sub-package anchoring.** A single repository often
   contains multiple independent libraries (`libs/math`, `libs/io`),
   each with its own `CMakeLists.txt` or `pyproject.toml`. Verify that
   the source loader accepts subpath URLs
   (e.g. `https://github.com/org/repo/tree/main/libs/math`) so
   `root_folder_name` anchors to `math` and raw-URL construction
   follows the single formula
   `<raw_base>/<version>/<repo_subpath>/<relative_path>` for both
   monorepo and whole-repo packages.

6. **C++ offloading threshold.** `tree-sitter` and `sqlite-vec`
   already execute in compiled C under the hood. Profile AST hashing
   and Tarjan SCC graph construction on a 10,000-file repository
   first; move graph/AST normalization into `cpp/` (CMake + CTest)
   only if Python processing exceeds roughly 1–2 seconds per thousand
   files.

## Revisit triggers

- **pydantic-ai.** Tool calling is served by our own
  transport/gateway seam — evaluated against `instructor`, `litellm`,
  `openai-agents`, and `pydantic-ai`, none of which replaces the
  gateway's policy layer (stack rotation, cool-off, rate limiting,
  JSON enforcement, tallying). If an autonomous, long-lived agent
  layer ever lands, re-evaluate `pydantic-ai` (sync `run_sync`,
  provider-agnostic) for *that* layer — not for the bounded tool
  loops shipped today.
