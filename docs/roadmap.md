# Roadmap

Work that remains to be done in `ai_librarian`. The architecture lives
in the [README](../README.md); landed work is in the git history.

The original plan is implemented. What is left is a handful of
measurements and decisions that need the working system to exist
first, plus one dependency we may revisit, plus one decision still
open from the first real-repo run (see "Decisions pending a ruling"
below).

## Open verification items

Each item says when we would act; none is scheduled.

1. **C++ template-heavy libraries and macro expansion.** Header-only
   libraries rely on templates and preprocessor macros that can
   obscure function signatures in raw `tree-sitter-cpp` output.
   Benchmark the C++ parser against real-world headers (Eigen or
   nlohmann/json-style code) to verify that template parameter lists
   and `namespace` qualifiers land cleanly in `qualified_name` and
   `signature`.

2. **Embedding vector dimension consistency in `sqlite-vec`.**
   `vec0` tables fix their float array length when created (1536 vs
   768). Half of this has landed: the indexer probes the live
   transport against the profile's configured dimension before any
   upsert and aborts the run with a "fix the dimension or switch the
   model, then reindex" error, and the store records `schema_version`
   in its `meta` table. What is still missing is the opposite
   direction: the store records neither `embedding_model` nor
   `embedding_dim`, so opening an existing index with a different
   width is undetected until a query returns garbage vectors. Add both
   rows on initialization and refuse to open a store whose recorded
   dimension disagrees with the profile.

3. **C++ overload mangling.** `tree-sitter-cpp` does not mangle
   overloads. Disambiguation itself has landed: a `#N` suffix is
   appended to colliding qualified names, ranked by relative path and
   line span, and the graph stage merges one logical entity across
   files so a declaration/definition split no longer produces
   duplicate ids. What remains is the *quality* of the disambiguator:
   `#2`/`#3` are positional, not semantic. Add a richer type/parameter
   string from a compiler front-end only if duplicate-`#N` ambiguity
   becomes a real retrieval problem — that requires a package symbol
   table.

4. **Query latency vs. accuracy (rewrite × rerank matrix).** The
   default search path spends two cheap query-LLM calls — input-path
   translation and return-path filtering — plus an embedding call;
   this buys caller-context protection rather than raw speed.
   Benchmark the 2×2 stage matrix with fast models (for example
   `google/gemini-2.5-flash` or `openai/gpt-4o-mini`), reporting
   per-mode p50/p95 latency *and* caller-context tokens saved by the
   return-path filter, then use the measurements to decide whether
   weak fast results should auto-escalate by retrying with the other
   stage. v1 behavior stays explicit and transparent either way. Both
   stages are already opt-out per call (`--no-rewrite` / `--no-rerank`,
   and the `rewrite` / `rerank` arguments of the search engine), so the
   measurement only has to run the four combinations.

5. **Monorepo sub-package anchoring — verified, one gap left.** A
   single repository often contains multiple independent libraries
   (`libs/math`, `libs/io`), each with its own `CMakeLists.txt` or
   `pyproject.toml`. Subpath URLs
   (`https://github.com/org/repo/tree/main/libs/math`) do anchor:
   `repo_subpath` is parsed from the URL, `root_folder_name` becomes
   the last subpath segment, and raw-URL construction follows
   `<raw_base>/<version>/<repo_subpath>/<relative_path>` for monorepo
   and whole-repo packages alike. Both shapes are covered by tests.
   What has *not* been exercised end to end is a real monorepo whose
   sub-packages have independent dependency sets — the anchoring
   plumbing is verified, per-sub-package indexing is not.

6. **C++ offloading threshold.** `tree-sitter` and `sqlite-vec`
   already execute in compiled C under the hood. Profile AST hashing
   and Tarjan SCC graph construction on a 10,000-file repository
   first; move graph/AST normalization into `cpp/` (CMake + CTest)
   only if Python processing exceeds roughly 1–2 seconds per thousand
   files.

## Decisions pending a ruling

Two design decisions were opened by the first real-repo indexing run
(a full pydantic clone at `/tmp/pydantic`: 3163 files parsed, 178
import roots classified, 53 EXTERNAL_UNRESOLVABLE). The deferral
machinery landed in the same session resolved the second one, so only
the scope question is still awaiting a ruling. The resolved decision is
kept below because its sub-decisions are the reference for the deferral
contract; the websearch round-2 run is kept because one of its
observations is still open.

### Scope knob for whole-tree indexing (`source_ignore_globs`)

The pydantic run indexed the whole tree, including vendored corpora
(`tests/benchmarks/corpus/` pulled in `httpx2`, `pyodide`,
`micropip`, `pytest_benchmark`, ...). Vendored code produced 53
EXTERNAL_UNRESOLVABLE roots, consumed 22 of 26 websearch calls, and
would pollute the final index. A scope knob would let an operator
exclude files that are not part of the library surface.

What exists today is only the generic layer: the loader skips a fixed
set of ignored directory names, honours the package root's
`.gitignore`, and drops a fixed set of file suffixes. There is no
user-configurable glob list, so an operator cannot express "exclude
`tests/**`" without editing the tree or the source.

Still open:

- **Where configured:** CLI flag vs config key. A CLI flag only
  forces every operator to repeat exclusions; a config key only
  prevents one-off exclusions. Both, with CLI winning over config,
  is the pragmatic split to decide.
- **Glob semantics:** anchored relative-path fnmatch (`tests/**`) vs
  substring matching (`corpus/`). Anchored fnmatch with `**` and `*`
  is the current leaning; it needs a written spec and tests.
- **Interaction with existing filters:** how the knob composes with
  the loader's existing ignore handling and with the parse stage's
  per-file error skipping.
- **Filestamps for excluded files:** skip filestamping excluded
  files, or stamp-and-skip so a later narrowed-wider run still
  reuses the cache when the glob list changes? Stamping keeps
  filestamp reuse coherent across scope changes; skipping keeps the
  store free of excluded-tree entries.

Alternatives considered and declined:

- **Auto-detect vendored code heuristically:** rejected — unreliable,
  and it silently changes what gets indexed between runs.
- **Index everything, filter at query time:** rejected — it spends
  parse and websearch budget on content agents should never retrieve.

### Persist-structural-index-on-LLM-failure (RESOLVED)

The second decision is resolved by the deferral machinery (git
`38a71bd`): a summarize or embedding failure defers the affected
items with cascade to dependents, persists structural records (text
search keeps working, no vector), retries within the run (2 repair
rounds), and repair happens on the next index run. The CLI exits 2
for "completed with deferrals"; hard failures still exit 1.

Sub-decisions made en route, recorded for context:

- **Item granularity:** one ledger entry per summarize item (symbol /
  SCC cluster / class-with-methods) — one LLM call served those
  members together, so they defer together.
- **Embed-only repair:** an embed-deferred item whose summaries are
  hash-fresh re-embeds from stored summaries without a chat
  round-trip.
- **Hard aborts unchanged:** the embedding-dimension probe and the
  missing-dependencies gate remain run-level aborts; the per-package
  completion marker stays all-or-nothing.
- **Exit-code ordering:** a hard failure (non-empty tally) beats the
  deferral exit 2.

### Superproxy round-2 run (real keys through the proxy) — DONE

The keyless websearch chain (ddg → yahoo) proved flaky in the pydantic
run (22/22 searches empty, burst throttling). Round 2 has since run:
the per-API lane was live-smoked through `tools/superproxy` with real
keys (tavily + LLM), producing 4 searches and 4 API summaries on the
first run, then 0 searches and 4 global-cache hits on the second. The
keyed backends do fix the throttling, `backend_urls` routing works, and
all backends stayed additive — no behavior change for existing configs.

One question from that section is still unanswered: how the exit-2
deferral count behaves under a real provider when rate limits are
actually hit. The expectation stands at 0 deferrals for a healthy run;
if deferrals start showing up under load, they point at rate limits to
configure. Treat it as an observation to make on the next real
provider run, not as outstanding work.

## Revisit triggers

- **pydantic-ai.** Tool calling is served by our own
  transport/gateway seam — evaluated against `instructor`, `litellm`,
  `openai-agents`, and `pydantic-ai`, none of which replaces the
  gateway's policy layer (stack rotation, cool-off, rate limiting,
  JSON enforcement, tallying). If an autonomous, long-lived agent
  layer ever lands, re-evaluate `pydantic-ai` (sync `run_sync`,
  provider-agnostic) for *that* layer — not for the bounded tool
  loops shipped today.
- **Per-API websearch cache pruning.** The global
  `websearch:api:{root}:{api}` records are TTL-bounded but not
  size-bounded: `cache_ttl_s` expires them lazily on read (0 = never
  expire), so a long-lived store with the default configuration
  accumulates one record per distinct API it has ever described. A
  later change could sweep them with an LRU or a last-hit refresh once
  real runs show the table is worth cleaning.
- **Summary prompt lists APIs the symbol does not call.** The "well-
  known dependencies in use" block is built from the usage surface of
  every root the item touches, capped at the first eight API names per
  root, rather than from the APIs actually attributed to that item's
  members. Two consequences: a symbol is told about sibling APIs it
  never calls, and a large root is silently truncated at eight. The
  fix is to intersect with the per-API symbol attribution the usage
  surface already carries; it is deferred because prompt content feeds
  the summary freshness hash, so changing it invalidates every stored
  summary. Fold it into the next full reindex rather than shipping it
  alone.
- **Deep-header C++ attribution.** Known v1 limitation of the per-API
  lane: an API used only through a transitive header attributes to
  the direct include's root, or degrades to unknown when that direct
  include is not package-resolvable. Deep-header APIs never
  mis-attribute to a wrong root; they land in the unknown-root lane.
  Revisit if attribution misses show up in the e2e3 corpora.
