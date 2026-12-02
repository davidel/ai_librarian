# E2E Status

Last updated: 2026-12-02 (end of session). Next session continues with
the remaining fixture onboarding (see Roadmap).

## Rigs

Two complementary end-to-end rigs live under `scripts/`:

| Rig   | Scope                                           | Network |
|-------|-------------------------------------------------|---------|
| e2e2  | Full pipeline incl. LLM summaries + websearch   | live (superproxy :9400) |
| e2e3  | Parse + gate + graph + store only (this report) | none (socket-spy enforced) |

e2e3 runs the real `IndexPipeline` over real repositories with a stub
LLM transport (public `FakeLLM` seam: valid summary payloads for both
schemas, sha256-hash embeddings) and `websearch_config=None`. A socket
spy counts every connect attempt made while the pipeline runs; a
nonzero count fails the run, so "no network" is enforced, not assumed.

## Verified results (2026-12-02)

| Fixture | Commit | Checks | Symbols | Edges | Cold run | Warm run |
|---------|--------|--------|---------|-------|----------|----------|
| attrs   | `cfc9a33b` | 47/47 | 250 | 100 | 12.8s | 5.5s |
| fmt     | `50ba042c` | 36/36 | 891 | 457 | 161.9s | ~162s |

- Zero socket connects in every run; zero deferred symbols; zero parse
  errors beyond the documented known-limits files.
- `dep_tree_hash` stable across cold/warm runs (determinism anchor).
- Warm reruns confirm stamp-based idempotency (212 fresh skips when
  store is warm).

## Assertion families (per fixture, curated only — no snapshot diffs)

1. Walk: expected source files present (language-agnostic walk).
2. Parse health: `stats["parse_errors"]` empty, or every flagged file
   explained by `allowed_zero_symbols` in ground truth (shims,
   known parser limits).
3. Headline symbols: hand-picked qualified ids present in the store.
4. Gate verdicts: sampled import roots land in the right class
   (INTERNAL / KNOWN / EXTERNAL).
5. Usage surface: frozen used-API sets for stable stdlib roots.
6. Anchor edges: hand-verified caller→callee pairs frozen in YAML.
7. Store round-trip: symbol/edge minimums, zero deferrals, zero
   websearch calls.

Ground truth lives in `scripts/e2e3/ground_truth/<fixture>.yaml`.
Every value in those files was verified against the live store before
being frozen (the initial draft contained 9 unverified claims; all 9
were caught by the claim-by-claim verification pass and replaced).

## Library fixes landed from e2e3 findings

All five came from running the pipeline over real `fmt` headers — none
were visible through the synthetic demo repos:

1. `_local_modules` (pipeline): C++ files now contribute directory and
   file-name anchors, so quoted sibling includes (`"core.h"`) resolve
   INTERNAL. Previously C++ packages could never resolve them (the
   set was built from `.py` files only; e2e2's demo masked this because
   all its quoted includes were `<pkg>/file.hpp` style, and the package
   name was separately injected).
2. `cpp_adapter._walk`: `None`-guard for function symbols (function
   pointers/arrays return None; crashed `disambiguate_overloads`).
3. `cpp_adapter._walk`: `template_declaration` now discovers inner
   class/struct definitions. fmt/nlohmann-style headers are mostly
   template classes; 13/16 fmt headers were silently empty before.
4. `cpp_adapter._walk`: descent into preproc containers
   (`preproc_ifdef` / `preproc_if` / `preproc_else` / `preproc_elif`)
   — include guards wrap the entire body of real-world headers.
5. `_graph_stage`: package-wide overload disambiguation. C++ splits one
   logical entity across files (declaration in `x.h`, definition in
   `y.h` share a qualified name); per-file numbering left duplicate ids
   that crashed graph build. Python is unaffected (module-prefixed
   qualified names cannot collide across files).
6. `_parse_stage`: zero-symbol parse results are surfaced in
   `stats["parse_errors"]` (and logged) instead of silently conflated
   with clean parses. A 200KB file devolving into a single tree-sitter
   ERROR node used to vanish with no signal.

## Known parser limits (documented, not silently ignored)

- `fmt` files driven by macro-openers (`FMT_BEGIN_NAMESPACE`,
  `extern "C"` under preproc conditionals) still collapse into
  tree-sitter ERROR nodes or yield no discovery targets:
  `args.h`, `color.h`, `fmt-c.h`, `format.h`. Parse health flags them
  every run; ground truth whitelists them explicitly.
- Namespace prefixes opened by macros (`FMT_BEGIN_NAMESPACE`) are
  absent from qualified names (`::format_to` instead of
  `::fmt::format_to`).
- Zero-symbol shims are legitimate: `fmt/include/fmt/base.h` (pure
  include shim), `attrs` re-export modules (`validators.py`,
  `converters.py`, `filters.py`, `setters.py`, `exceptions.py`).

## Repo status / hygiene

- `requests` and `nlohmann-json` fixtures: declared in
  `fetch_fixtures.py` with placeholder SHAs, not yet cloned/run.
- Scratch artifacts (repo clones, dbs, exports, run logs) live under
  `.chatty/scratch/e2e3/` (gitignored); `scripts/e2e3/` contains only
  test files and configs.

## Roadmap (next session)

1. Onboard `requests` (expect urllib3/charset_normalizer KNOWN verdicts)
   and `nlohmann-json` (template-heavy; exercises fix #3 hard).
2. Unit tests for the six library fixes (public `run()` seam only).
3. Ground-truth schema unit test (`tests/python/test_e2e3_ground_truth.py`).
4. Two full blessed runs (both fixtures, `--fresh`), baselines into
   `scripts/e2e3/README.md`.
5. Revisit the macro-namespace gap (`FMT_BEGIN_NAMESPACE`) if qualified
   names matter for retrieval quality; otherwise document as accepted
   limit.
