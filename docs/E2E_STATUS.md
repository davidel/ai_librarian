# E2E Status

Last updated: 2026-12-05 (compile-commands flag source + e2e3 runner
flip). Previous checkpoint: 2026-12-03 (R3 Phase A). Blessed run
baselines live in `scripts/e2e3/README.md`.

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

## Verified results (2026-12-05, compile-commands runner flip)

Runner: `scripts/e2e3/run_offline.py` now resolves
`compile_commands.json` per the shipped default (`INDEXER_COMPILE_COMMANDS=auto`;
`off` keeps the legacy heuristic run for A/B). Golden:
`check_cpp_fixes.py --scenario cascade` re-blessed 2345 → 2324
(environment/toolchain drift, reproduced identically on pre-change
main).

| Fixture       | Commit | Checks | Notes |
|---------------|--------|--------|-------|
| demo-bazel    | tracked fixture | **11/11** | Discovered workspace DB (Bazel `rules_cc`); exercised end to end: `main→greet` edge + define-gated `greet()` only with real flags (`off` = 7/9). Lives under `scripts/e2e3/fixtures/demo-bazel/`, drift-checked against the GT content-hash pin. |
| pybind11      | `a2e59f0e7065` | 36/36 | Header-only workspace (`include/pybind11`): generation soft-falls back with a `generate-failed` event; identical to `off`. |
| fmt           | `50ba042c` | **40/40** | Full pass on the regenerated snapshot; GT anchor edges re-blessed to intra-core.h rows (old rows were toolchain drift, same family as the golden re-bless). |
| abseil-cpp    | `255c84da` | **18/18** | 52s; two new allowlist entries (see GT comment); generation soft-falls back (tally event) because the *pruned* CMake configure fails — honest. |
| nlohmann-json | `9cca280a` | **28/28** | Full pass after the fixture was actually fetched (the earlier "stale snapshot" failures were unfetched-repo artifacts). |
| attrs / requests / httpx / pydantic | pinned | 47/47, 35/35, 36/36, 41/41 | Python fixtures, unaffected; baselines re-verified after the fetch. |

- Zero socket connects in every run; zero deferred symbols; parse
  errors limited to the documented shims.
- The `demo-bazel` fixture is the first end-to-end negative-path A/B:
  the same workspace passes with real flags and fails (define-gated
  header unparsable, `greet` absent) with `INDEXER_COMPILE_COMMANDS=off`.

## Verified results (2026-12-03, post-cascade)

| Fixture       | Commit | Checks | Symbols | Edges | Cold run | Warm run |
|---------------|--------|--------|---------|-------|----------|----------|
| attrs         | `cfc9a33b` | 47/47 | 250 | 100 | 7.8s | ~1.6s |
| fmt           | `50ba042c` | 40/40 | 2111 | 122 | 66.8s | ~15.0s |
| nlohmann-json | `9cca280a` | 28/28 | 984 | 9 | 47.1s | ~22.5s |
| requests      | `021dc729` | 35/35 | 1000 | 304 | 11.6s | ~3.0s |

- Zero socket connects in every run; zero deferred symbols; zero parse
  errors beyond the documented known-limits files.
- nlohmann-json is the second macro-namespace corpus
  (`NLOHMANN_JSON_NAMESPACE_BEGIN`): 99.4% `::nlohmann` prefix once
  the clang include-root fix (wrapper TU needs `-I` against the
  package root) landed. Its structural parse does not total-loss,
  so the rescue quality depends entirely on that fix.
- requests exercises the deps-first lane end to end (`deps:` in its
  ground truth): urllib3/certifi/idna index first into the same
  store; the consumer's verdicts read `INTERNAL package:<provider>`
  (the resolvable-EXTERNAL contract, not the ecosystem-KNOWN lane
  the original roadmap predicted). The urllib3 provider is a curated
  requests-consumer surface with contrib/ + http2/ pruned.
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

All seven came from running the pipeline over real corpora (fmt, then
nlohmann-json) — none were visible through the synthetic demo repos:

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
7. `cpp_adapter._function_symbol`: friend definitions with long
   class-name return types (`friend json_pointer operator/(...)`)
   parse as a qualified_identifier holding the return type + name
   with NO `::` — the out-of-line member split crashed with
   IndexError; reference-returning member operators
   (`tp& operator/=(...)`) were silently DROPPED (the
   `reference_declarator` wrapper hid the `function_declarator`).
   Found by nlohmann-json's `json_pointer.hpp`.
8. `clang_ng_backend._parse`: the wrapper TU needs `-I` against the
   package root, not just the file's own directory — angle-bracket
   includes (`<nlohmann/detail/...>`) resolve from the include root,
   and the macro chain that opens the namespaces lives there.
   Without it every nlohmann symbol loses its namespace prefix.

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
  toolchain directories (`ext/`, `bits/`, `sys/`, `experimental/`,
  ...) fall back to KNOWN only after the full
  local/indexed/registry ladder fails; `<mystery/lib.h>` is still
  EXTERNAL. The `experimental/` entry was added onboarding
  nlohmann-json (`std_fs.hpp` pulls `<experimental/filesystem>`, a
  compiler polyfill, not package source).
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

- All four fixtures are pinned, cloned, and verified: attrs, fmt,
  nlohmann-json (`9cca280a`, v3.11.3), and requests (`021dc729`,
  v2.32.4) whose ground truth carries `deps: [urllib3, certifi,
  idna]` (provider SHAs pinned in `fetch_fixtures.py`).
- Scratch artifacts (repo clones, dbs, exports, run logs) live under
  `.chatty/scratch/e2e3/` (gitignored); `scripts/e2e3/` contains only
  test files and configs.

## Roadmap (R3: resolution-driven rethink, next session)

Context: two complaints drive R3 — per-file libclang rescue is
O(files x closure) (~12 min on abseil), and classification leans on
hand-curated tables (`_TOOLCHAIN_INCLUDE_DIRS`, `_CPP_ECOSYSTEM`).
Phase A (landed, `3e67ea7`) made single-session clang extraction the
native C++ path: one covering TU per plan + batch wrappers, AST cache
per batch (abseil closure: 173 wrapper re-preprocesses -> 19 TUs,
66.5s; fmt 54.4s), attribution walks emitting `ResolveEvent`s for
every directive line (resolved path, includer, spelling), and
`pipeline._session_parse` wired as the parse stage with the per-file
ladder kept as clang-down fallback. Remaining:

1. **Gate rung 0 from resolve events (Phase B classification).**
   Feed `pipeline`-carried `ResolveEvent`s into `ImportGate.classify`
   as rung 0: resolved inside the package -> INTERNAL; resolved under
   the clang toolchain prefix -> toolchain-KNOWN; resolved elsewhere /
   unresolved -> fall through to the existing ladder. Demote
   `_TOOLCHAIN_INCLUDE_DIRS` to a clang-unavailable fallback only,
   then re-pin fixture YAMLs on the R3 verdict model via the harness.
2. **Two-tier LLM policy (Phase C).** Zero LLM calls at index time;
   generate summaries lazily for top-K results on retrieval / API
   surface queries only.
3. **abseil-cpp fixture** (deferred, clone pinned at `4447c756`,
   LTS 20240722.0, workspace `.` since quoted includes are
   repo-root-relative). On R3 it should land without the old
   per-file-rescue cost. Curation notes, kept here so they survive
   scratch cleanup: prune (basename fnmatch) `*test*`, `*benchmark*`,
   `test_util*`, `test_helpers*`, `ci/` and copts tooling; ~60 legit
   zero-symbol config/macro headers (`absl/base/*.h`, ctype
   specialization shims, `ci/absl_alternate_options.h` — full list
   generated by probe) need whitelist or gate handling; gmock/gtest
   includes (`scoped_mock_log.h`) are curated KNOWN via the registry
   as gtest siblings, NOT toolchain-dir (quoted form is deliberately
   not builtin-eligible). Bonus: the platform include roots
   (sanitizer, linux, android, nacl, zircon, fuchsia, lib,
   CoreFoundation, emscripten) currently added to
   `_TOOLCHAIN_INCLUDE_DIRS` should be obsoleted by gate rung 0.
