# E2E Status

Last updated: 2026-12-03 (end of session). Next session continues with
the remaining fixture onboarding and test gaps (see Roadmap).
Blessed run baselines live in `scripts/e2e3/README.md`.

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

## Verified results (2026-12-03, post-cascade)

| Fixture | Commit | Checks | Symbols | Edges | Cold run | Warm run |
|---------|--------|--------|---------|-------|----------|----------|
| attrs   | `cfc9a33b` | 47/47 | 250 | 100 | 7.8s | ~1.6s |
| fmt     | `50ba042c` | 40/40 | 2111 | 122 | 66.8s | ~15.0s |

- Zero socket connects in every run; zero deferred symbols; zero parse
  errors beyond the documented known-limits files.
- fmt triples the structural symbol baseline (891 → 2111) because the
  libclang-ng cascade rescues the macro-namespace headers (see below);
  the check count moved 36 → 40 for the same reason: `fmt.yaml` was
  re-curated against the cascade baseline (prefixed headline ids,
  anchor edges, import verdicts keyed by importing file) rather than
  the structural-only era.
- Edge counts are not comparable across routes: the clang path pins
  380 call-site evidence over 122 unique edges; the old structural run
  counted 457 edges from its own (different) extraction.
- `dep_tree_hash` is bit-identical across the cold and warm fmt runs
  (determinism anchor).
- Warm reruns confirm stamp-based idempotency (2099 of 2111 fmt
  symbols skipped as fresh when the store is warm).
- fmt cold dropped 161.9s → 66.8s despite tripling symbols: call-edge
  resolution now uses a qualified-name index instead of a linear scan
  (5.3x on the e2e3 workload).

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

- RESOLVED (was roadmap item 5): macro-opened namespaces
  (`FMT_BEGIN_NAMESPACE`) collapsed tree-sitter into ERROR nodes with
  unqualified names. The pipeline now cascades: the structural parse
  runs first, and when its result is suspect (total symbol loss or
  bogus namespace-level functions) the file is re-extracted with
  libclang-ng, which yields correctly qualified names
  (`::fmt::format_to`) behind a std-leak guard. Availability is
  conditional: `libclang-ng` is deliberately not a declared dependency
  (commented out in `pyproject.toml`), and without it the pipeline
  degrades to the structural baseline — that degraded route is pinned
  by `check_cpp_fixes.py --scenario blocked` (9/9), the cascade route
  by `--scenario cascade` (9/9).
- Cascade-only behavior worth knowing: clang-path imports are raw
  spellings (`<cstdio>` bracket-verbatim), so bracket includes under
  toolchain directories (`ext/`, `bits/`, `sys/`, ...) fall back to
  KNOWN only after the full local/indexed/registry ladder fails;
  `<mystery/lib.h>` is still EXTERNAL.
- Structural-route blind spot (unfixed, low impact): includes nested
  inside preproc conditionals are invisible to the top-level-only
  include walk; fmt's `ostream.h` pulls `<ext/stdio_filebuf.h>` this
  way. The clang route sees them, which is what motivated the
  toolchain-directory gate rule.
- Cascade stragglers (accepted): 15 unprefixed extern-"C"/file-scope
  globals declared in `fmt-c.h` — `::fmt::` prefix coverage is 99%.
- Zero-symbol shims are legitimate: `fmt/include/fmt/base.h` (pure
  include shim, zero symbols on BOTH routes — not a rescue target),
  `attrs` re-export modules (`validators.py`, `converters.py`,
  `filters.py`, `setters.py`, `exceptions.py`).

## Repo status / hygiene

- `requests` and `nlohmann-json` fixtures: declared in
  `fetch_fixtures.py` with placeholder SHAs, not yet cloned/run.
- Scratch artifacts (repo clones, dbs, exports, run logs) live under
  `.chatty/scratch/e2e3/` (gitignored); `scripts/e2e3/` contains only
  test files and configs.

## Roadmap (next session)

1. Onboard `requests` (expect urllib3/charset_normalizer KNOWN verdicts)
   and `nlohmann-json` (template-heavy; exercises the cascade via
   `NLOHMANN_JSON_NAMESPACE_BEGIN` — same macro trick as fmt).
2. Unit tests for the six library fixes (public `run()` seam only).
3. Ground-truth schema unit test (`tests/python/test_e2e3_ground_truth.py`).

Done this session: blessed `--fresh` baselines for both fixtures into
`scripts/e2e3/README.md`; macro-namespace gap resolved by the
libclang-ng semantic fallback cascade.
