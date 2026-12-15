# Change Plan — Evidence-First Indexing (Phases 1–5)

This plan implements four previously agreed design decisions, in four
independently reviewable and committable phases, plus a final
proportion/readability verification phase (Phase 5). It is a plan
document only; the code carries no references to it.

## Agreed principles (decided, not reopened here)

1. **Manifest-first indexing surface.** Each project declares what to
   index through its native manifest/build configuration (Python
   packaging metadata; C++ CMake/Meson/Bazel/Make/compile DBs; SV
   filelists/core files). Multiple manifests in one project compose
   (e.g. Python + pybind11 C++). Source-tree discovery is a last-resort
   fallback only when no usable declaration exists.
2. **Build evidence first, then tree evidence.** Build/config evidence
   is authoritative where available. If absent, a unique in-tree path is
   itself evidence: `.../generic/stage1/dependencies.h` resolves
   `<generic/stage1/dependencies.h>`, and the discovered `.../` prefix
   may be learned as an include root. Ambiguous matches are never
   guessed.
3. **Gate authority and missing dependencies.** Genuine missing core
   dependencies still fail fast. For C++, libclang evidence is
   authoritative where project defines/include paths are supplied;
   preprocessing-eliminated includes do not fail solely from structural
   records. For Python, optionality is never inferred from
   `try`/`except ImportError` sniffing; manifest-declared optional
   components are the evidence for non-fatal absence.
4. **Zero-symbol files get a reason, not a pardon, and never invented
   symbols.** When a file yields no symbols, establish why: the
   extractor's own evidence (libclang under the real build flags;
   the tree-sitter tree) must say the code is legally symbol-free.
   If symbols exist and we missed them, fix the extractor. Fixture
   `allowed_zero_symbols` lists stay hand-curated until a fixture
   proves otherwise — no derived-class taxonomy in product code.

Parked (explicitly later): the pyslang migration for SystemVerilog.
Until then SV remains tree-sitter-based; the deferred pin
`test_namespacing_pins.py::test_r1_sv_guarded_missing_is_not_fatal`
stays intentionally red.

## Current state (verified seams)

- `ParseStage` (`indexer/parse_stage.py`) already resolves compile-DB
  flag groups (`compile_db.build_flag_groups` → wire tuples of
  `(flags_tuple, files_tuple)`, a pair with empty `files` being the
  fallback group) and stores them on `state.parse.flag_groups` /
  `flag_source` / `compile_db_fallbacks` (`indexer/run_state.py`,
  `ParseRunData`). The clang session runs with those flags and records
  `resolve_events` (`ResolveEvent(spelling, includer, resolved_path)`,
  `parsing/proto.py`) plus probed `system_include_dirs`.
- `GateStage.run(state, parse_results)` builds an `ImportGate` with
  `system_include_dirs=state.parse.system_include_dirs` but **does not
  consume `flag_groups`** — so `-I src` evidence never reaches
  classification. Its per-file import loop already has an adapter-owned
  ladder seam: `instance.include_candidates(raw, rel)` (instance hook on
  `LanguageAdapter`, `parsing/base.py`), tried against `parse_results`
  before falling back to the class-level `resolve_file_relative`. The
  hint is only the including relative path — no build directories.
- `CppAdapter` (`parsing/cpp/cpp_adapter.py`) exports
  `resolve_file_relative(raw_import, including_rel)` for quoted includes
  only; bracket includes are classified by root ladder
  (`import_roots` → local/indexed/registry/builtin/external in
  `ImportGate._resolve`, `indexer/import_gate.py`). There is no
  instance `include_candidates` on the C++ adapter, and no `-I`
  ingestion anywhere in the gate.
- Include attribution already exists for resolved spellings:
  `include_index.build_reverse_index(resolve_events, spelling_roots)`.
- `IndexPipeline` (`indexer/pipeline.py`) builds per-package adapter
  instances and shares them with parse/gate/graph stages; `GateStage`
  receives `adapters=` (instances) at construction. Run-scoped evidence
  (system dirs today) arrives via `state.parse.*` in `run()` — the
  pattern Phase 1 follows for flag groups.
- Zero-symbol files are currently merged into `parse_errors` with one
  generic note (`indexer/parse_stage.py`); `state.parse.zero_symbol_files`
  records rel → symbols. The e2e3 harness
  (`scripts/e2e3/run_offline.py`) forgives them only via per-fixture
  `allowed_zero_symbols` path lists in ground-truth YAMLs.
- Scope today: `walk_source_files` in parse stage takes everything
  under ignored-dir filtering; fixture YAMLs carry `prune` lists to
  carve out surfaces by hand (simdjson kernel TUs, ibex DV/formal
  noise). `LoadedSource` already carries `manifests: tuple[ManifestInfo]`
  (`indexer/source_loader.py`); manifest parsing stays adapter-owned
  and non-executing (the loader's honesty rule).

---

## Phase 1 — C++ build-evidence includes → gate + in-tree root learning

Goal: a bracket include that the project's own build evidence (compile
DB `-I`/`-isystem`/`-iquote`) or its own source tree (unique path)
places inside the package classifies INTERNAL without fixture prunes
and without guessing. The motivating case is simdjson: kernel TUs under
`src/` include `<generic/stage1/dependencies.h>` etc., resolvable only
via build `-I src` and/or the in-tree `src/` prefix — today forced into
the ground truth as a pruned directory.

### 1.1 Thread flag-group include dirs from parse state into the gate

- `ParseRunData` already carries `flag_groups`. `GateStage.run` reads
  `state.parse.flag_groups` (same pattern as `system_include_dirs`) and
  derives, per run, a read model — implementation detail, not a new
  public type: for each group, its include directories parsed from
  `-I`/`-isystem`/`-iquote` (both split and glued forms; `_PATH_TAKING`
  in `parsing/cpp/compile_db.py` is the reference grammar), plus the
  group's file set. The fallback group (empty files tuple) applies to
  every file not listed elsewhere — mirroring session semantics.
- The gate resolves those directories against the workspace: flag
  groups are already absolute-anchored by `compile_db._anchor_flags`
  (relative `-I` made absolute against the entry's build directory), so
  the gate converts each dir to a workspace-relative POSIX prefix via
  `os.path.relpath` against the package/workspace root and **discards
  dirs outside the package** (containment: build evidence may point at
  vendored trees outside the root; those are external by definition and
  must not become INTERNAL). Executors/realpath semantics follow
  `compile_db._entry_rel` (realpath, `..` rejection).
- Result per including file: ordered tuple of workspace-relative
  include-dir prefixes contributed by its flag group (specific group
  first per session matching, then fallback group). A file with no DB
  entry and no fallback group gets `()` — Phase 1 changes nothing for
  DB-less packages except 1.2.

### 1.2 Adapter seam: include candidates with build dirs

- Extend the instance hook on `LanguageAdapter`
  (`parsing/base.py`): `include_candidates(raw_import, including_rel,
  include_dirs=())` — the new parameter defaults to empty so existing
  adapters (SV, Python) and existing callers are untouched. The gate
  passes the per-file dirs from 1.1; adapters that cannot use them
  ignore them.
- `CppAdapter` gains an instance `include_candidates`:
  1. Existing behavior first: quoted form resolves file-relative via
     `resolve_file_relative` (includer-dir semantics unchanged).
  2. Bracket form `<a/b/c.h>`: candidate `posixpath.join(dir, a/b/c.h)`
     for each dir in `include_dirs`, in order. The gate checks these
     against `parse_results` exactly like today's ladder candidates.
     First contained candidate that exists wins (same contract as the
     SV ladder).
- Kept adapter-owned: the gate supplies directories, the adapter owns
  spelling rules (bracket vs quoted, normalization, containment of the
  joined path). No C++ grammar leaks into generic gate code.

### 1.3 In-tree unique-suffix fallback with learned roots

- When neither build dirs nor the file-relative ladder resolve a
  bracket include, the gate consults a package-level suffix index built
  once per run from `parse_results` keys: for each rel path, every
  suffix (`generic/stage1/dependencies.h`, `stage1/dependencies.h`,
  `dependencies.h`). Index maps suffix → set of rel paths. Memory is
  O(total path depth) — negligible.
- Resolution rule (unique-suffix only): if the raw bracket body
  resolves to exactly one in-tree rel path, verdict is INTERNAL and the
  gate **learns the prefix** (`rel[:-len(body)]`, i.e. `src/`) as a
  run-scoped include root for that language, consulted before the
  suffix index on later includes (O(1), no repeated walks). If the body
  matches more than one in-tree file, no guess: classification falls
  through to today's ladder unchanged (registry/builtin/external).
- Scope discipline: this rung runs only for the adapter that declares
  it via the same include-candidates seam (C++ in Phase 1); SV's
  existing unique-basename rung is the precedent, generalized to full
  suffixes. Python imports never touch it.
- Single-segment bodies (`<vector>`) are deliberately excluded from the
  suffix rung: a bare basename is exactly the guessing the ladder
  discipline forbids for C++; system/registry classification already
  covers them. (Quoted single-segment includes keep today's
  includer-dir resolution.)

### 1.4 Clang authority (resolve_events)

- The session already records, per parse, which spellings clang
  resolved and to what realpath (`state.parse.resolve_events`). Gate
  rule, applied only where a session parse actually ran for the
  including file's language:
  - A spelling clang resolved **inside** the package is INTERNAL even
    if structural evidence disagrees (build dirs prove it; 1.1/1.3
    normally agree, clang is the backstop).
  - A structural spelling clang **eliminated** (absent from that file's
    resolve events under a flag-bearing session parse, e.g. dead
    `#ifdef` branch) is recorded but never fatal on its own: it does
    not enter `externals`/`unresolvables`. Implementation: the gate
    builds the per-file set of clang-seen spellings from
    `resolve_events` (includer → spellings, both resolved and not);
    a structural-only spelling in a session-covered file is classified
    through the ladder but excluded from the fatal lists (new
    run-stats surface: `gate.eliminated_includes` count/list, so the
    tolerance is auditable, never silent).
- Where no session ran (SV, Python, or C++ without backend — noting C++
  REQUIRES_SESSION_PARSE hard-fails without its backend, so "no session"
  for C++ means structural-only packages in tests), structural rules
  1.1–1.3 apply unchanged and nothing is eliminated.

### 1.5 Tests (public APIs only; no `_`-prefixed poking)

New test module, e.g. `tests/python/test_gate_include_evidence.py`,
driving `IndexPipeline`/`GateStage` through public constructors and
tmp workspaces (established fakes for store/gateway reused):

1. Fake compile DB with `-I src`; TU includes
   `<generic/stage1/dependencies.h>`; header under `src/generic/...`
   → INTERNAL, run succeeds (simdjson shape, no prune).
2. No DB; unique in-tree `src/generic/stage1/dependencies.h` → INTERNAL
   via suffix rung; a second TU including
   `<generic/stage1/other.h>` (sibling added under `src/`) resolves via
   the learned `src/` root.
3. Ambiguous suffix (two in-tree homes for `a/b.h`) → stays EXTERNAL
   (fatal under policy=never; websearch-laned otherwise) — no guess.
4. `-I` dir outside the package root → not INTERNAL (containment).
5. Clang-eliminated include: session-covered file whose structural
   scan sees a dead-branch include absent from resolve events → not
   fatal, counted in stats; same spelling with no session → still
   fatal (pins the authority boundary).
6. Regression: existing gate/compile-db/C++ tests green untouched;
   DB-less C++ packages behave byte-identically (verdict mapping).

### 1.6 Fixture migration

- `scripts/e2e3/ground_truth/simdjson.yaml`: drop the `src/` prune;
  kernel TUs and their `<generic/...>`/`<internal/...>` includes become
  in-scope via 1.1–1.3. Re-verify symbol/edge counts offline
  (`connects=0`) and update the YAML counts/verdicts accordingly. The
  arch-dispatch zero-symbol headers stay listed in the fixture's
  `allowed_zero_symbols` (hand-curated; Phases 2–3 did not change
  this), not handled here.

### 1.7 Verification

- `pytest tests/python` (excluding the one intentionally-red SV pin),
  Ruff clean (no suppression annotations), yapf with `.style.yapf`
  (2-space, Google).
- e2e3 offline runs for simdjson + spot-checks (spdlog, abseil) to
  prove no verdict regressions.

---

## Phase 2 — Manifest-first scope in the loader

Goal: the project's own declaration decides the indexing surface;
fixture `prune` lists disappear. Seam: `LoadedSource.manifests`
already exists; scope enforcement lands where the walk happens.

### 2.1 Adapter scope hook

`LanguageAdapter.declared_source_files(workspace, manifests) ->
set[str] | None` — `None` means "no declaration from this adapter"
(tree fallback for that language). Implementations (all textual/
non-executing, per the loader honesty rule — manifest files are
parsed, never executed):

**Standing constraints (apply to all phases, verified in Phase 5):**
- No Python typing annotations and no dataclasses anywhere in new
  code — values stay plain (`dict`/`list`/`tuple`/`set`, the
  existing `namedtuple` style where a record is needed).
- Language-specific logic lives only inside its language adapter
  (`parsing/python/`, `parsing/cpp/`, `parsing/sv/`). Generic
  stages (loader, parse, gate) call adapter hooks and consume plain
  path sets; no `if language == ...` branching outside adapters.

- **Python:** `pyproject.toml` (`[tool.setuptools] packages/py-modules`,
  `[build-system]`-driven layouts, src-layout) and `setup.py`/`setup.cfg`
  package declarations via the existing AST/text readers; expand to
  `.py` files under the declared package dirs.
- **C++:** CMake `add_library`/`add_executable` source lists and
  `target_include_directories` (textual scan); Meson `files()`/target
  sources where present; a compile DB, when present, wins outright for
  the TU set (it is build evidence,_phase 1's source).
- **SV:** filelist (`.f`) readers — `-y` library dirs, `-v` files,
  `+incdir+`, `+define+` — hand-rolled for tree-sitter era; the future
  pyslang migration replaces the reader behind this same hook.

### 2.2 Loader/parse enforcement

- When any adapter declares a non-`None` set for its language, the
  loader records the union on `LoadedSource` (`declared_files`) and
  `walk_source_files` consumption in `ParseStage` restricts that
  language's files to declared ∪ **transitively reachable** files
  (headers/includes reachable from declared TUs enter scope even if
  unlisted — computed from parse imports one pass deep per hop, reusing
  Phase 1's candidate machinery; reachability is a closure, not a
  single hop).
- Per-language fallback is independent: a language with no declaration
  keeps today's tree walk verbatim. Multiple adapters declaring →
  union (Python + pybind11 C++ composes by construction). Declaration
  is a floor for its language, not a ceiling over other languages.
- **Reporting (mandatory):** run stats gain scope provenance —
  `scope_source: manifest|tree` per language, declared-file counts,
  excluded-undeclared counts. Silent scoping is forbidden.

### 2.3 Tests

Tmp trees via public pipeline API: `pyproject.toml` declaring
`src/pkg` with a stray `experiments/` module → stray not parsed; no
manifest → stray parsed (fallback pin). SV `.f` scopes RTL and drops
the DV directory. Python+C++ union (pybind11 shape). Compile DB wins
over CMake text scan when both present.

### 2.4 Fixture migration

- `ibex.yaml`: drop the ~40-entry basename prune list; the repo's own
  filelists scope RTL. Other fixtures: replace `prune` with manifest
  scoping where the upstream project declares one; keep `prune` only
  where a project genuinely declares nothing (documented in the YAML).

### 2.5 Verification

Full suite + all 17 e2e3 fixtures offline; stats assertions updated in
`test_e2e3_ground_truth.py` schema tests where scope fields appear.

---

## Phase 3 — Extractor completeness for zero-symbol files

Goal: a zero-symbol file's reason is established from the extractor's
own evidence. Two previously drafted designs were scrapped by the
owner (2026 review): (a) a `zero_symbol_reason(rel, text, symbols)`
text-scan hook, and (b) derived zero-symbol classes
(`zero_symbol_classes` stats + per-class harness caps + ground-truth
migration). Both are rejected: (a) pattern-matches emptiness without
evidence; (b) moves a fixture-curation concern into product code as a
classification taxonomy. Neither is implemented; do not resurrect
them without reopening this decision.

What stands instead:

- **C++:** legitimacy comes only from libclang fed the real build
  flags (compile DB `-D`/`-I`/`-std` via `compile_db.py` →
  `clang_plan` partitions — audited intact). A guarded-out or
  macro-only file is zero-symbol *because the flags selected it so*;
  heuristic-flag runs record the degradation in
  `compile_db_fallbacks` and their zeros stay unexplained/loud.
- **Python:** tree shape explains legitimately empty files (empty,
  docstring-only, import-only re-exports). The one real extractor
  bug found: bare `X: T` annotations were dropped by
  `_extract_global` (tree-sitter-python spells them `assignment`
  with a `type` child, no `right` field). Fixed: bare annotations
  emit globals. No symbols are invented for files that legally
  have none.
- **SV:** excluded — pyslang migration owns zero-symbol behaviour.
  Manual `allowed_zero_symbols` lists retained for all fixtures.

---

## Phase 4 — Gate: declared-optional non-fatality

Goal: manifest-declared optional absences are recorded, never fatal;
genuine missing core deps still fail fast. No AST sniffing anywhere.

### 4.1 Verdict and ladder rung

New verdict `IMPORT_OPTIONAL_ABSENT` in `import_gate.py`. The
classification ladder gains one rung: if the import root is in the
package's manifest-declared optional surface, verdict is
OPTIONAL_ABSENT — recorded in stats, excluded from `externals` and
from websearch lanes, never fatal.

### 4.2 Optional surface extraction

From `ManifestInfo` (already extracted by the loader): Python
`[project.optional-dependencies]` extras; C++ optional = declared but
not required (`find_package` without `REQUIRED`, CMake `OPTIONAL`
linkage where textual). `find_package(... REQUIRED)` absent is core —
fatal, unchanged.

### 4.3 Tests

Optional dep absent → verdict recorded, run succeeds, no lanes.
Required dep absent → still raises `MissingDependenciesError`
(existing tests pin this; keep green). Extras parsing via the existing
manifest readers.

---

## Phase 5 — Verification: proportion and readability (tail)

Goal: verify the implementation did **not** grow function/file sizes
out of proportion or prefer lazy (clever/terse/shortcut) code over
readable code. Verification only — no new features; any finding is
fixed by small, separately reviewable refactors (or reported as an
accepted exception with reason). Runs last, after Phases 2–4.

### 5.1 Size audit

- Baseline (at Phase 1 commit `32b85b9`, `src/ai_librarian`): 80
  files, 22,721 lines, 818 functions; largest file
  `parsing/python/python_adapter.py` (1,152 lines); 8 files >750
  lines; 10 functions >100 lines (worst: `GateStage.run` 278,
  `clang_session.parse_package` 268, `_run_auto_index` 161,
  `cpp_adapter.extract_file` 146, `_materialize_websearch` 192,
  `graph._resolve_one` 111, `source_loader.parse_remote_target` 106,
  `parse_stage.run` 120). Thresholds: no function >100 lines and
  no file >750 lines without a recorded exception.
- Per-phase deltas must be reported (lines added/removed, largest
  new/changed function). Phase 1's estimate (~350 lines) grew to
  +982/−60 — acceptable only because the growth was evidence-driven
  (1.4 mechanism replacement); Phase 5 confirms no phase-by-phase
  drift of that kind went unnoticed again.
- Any function/file crossing a threshold during Phases 2–4 must be
  split at a natural seam (extract helper with a clear contract),
  not merely re-wrapped.

### 5.2 Readability audit

- No lazy shortcuts: no shortened idioms that obscure intent, no
  duplicated logic across phases (reuse Phase 1 gate/evidence
  machinery for Phases 2–4 instead of parallel copies), no
  comments that restate code, no magic numbers without naming.
- Naming: new symbols follow existing module vocabulary (e.g.
  evidence/verdict/scope/provenance terms already in use); avoid
  inventing a parallel vocabulary.
- Error/evidence messages say what was checked and what evidence
  was missing; silent tolerance is not acceptable anywhere
  (eliminated/optional/deferred evidence is always counted).
- Refactoring must be behavior-preserving: full suite (minus the
  intentionally-red SV pin) + affected e2e3 fixtures stay green;
  public test APIs unchanged.

### 5.3 Exit criteria

- Audit table (file/function sizes vs baseline + thresholds)
  appended here (plan-internal; no code references to this doc).
- Every threshold crossing either split or recorded as an accepted
  exception with a one-line reason.
- `git diff --stat` per phase reviewed for proportion: small
  phases stay small; surprises explained in the Status section.

---

## Status

- **Phase 2: implemented, awaiting review** (uncommitted on `main`,
  on top of committed Phase 1 `32b85b9`). Delivered: base
  `declared_source_files` hook; Python reader (manifest spellings →
  `.py` expansion), SV reader (filelist members + bare-basename
  directory surface), C++ reader (compile-DB TUs); generic
  `ParseStage` scope filtering at both walks + post-parse
  reachability (include candidates with evidence dirs, package-import
  unique-anchor admission); `scope_source`/`scope_files`/
  `scope_excluded` stats provenance; gate ambiguous-in-tree rung
  (recorded, non-fatal, manifest-scope only — preserves the
  `test_r2` pin); ibex fixture migrated off `prune:` (GT now
  25/25 with declared-surface counts); `include_dirs_from_flags`
  moved to `include_index.py` (shared by gate + parse).
  Verification: full suite green except the intentionally-red SV
  pin; Ruff/yapf clean; e2e3 ibex 25/25, simdjson 11/11, spdlog
  19/19, abseil-cpp 19/19, all offline (`connects=0`). Size delta:
  +509/−99 across 13 files (+ new test module); no new function
  >100 lines (largest new: SV `declared_source_files` 83);
  pre-existing giants grew modestly (`GateStage.run` 278→298,
  `ParseStage.run` 120→128) — Phase 5 audit territory.
- **Phase 1: implemented, awaiting review** (uncommitted on `main`).
  Ships: gate build-evidence include dirs (1.1), adapter seam +
  C++ candidates (1.2), unique-suffix learned roots (1.3), clang
  backstop + eliminated tolerance (1.4), five public-API tests
  (`tests/python/test_gate_include_evidence.py`), simdjson fixture
  with the `src/` prune removed (threshold 44→53, 9 new `src/`
  zero-symbol entries — still hand-listed today; the Phase 3
  derived-class designs that would have absorbed them were
  scrapped, see Phase 3). Verified: full suite green except the
  intentionally-red SV pin; Ruff/yapf clean; e2e3 simdjson 11/11,
  spdlog 19/19, abseil 19/19, all offline (`connects=0`).

### Phase 1 discoveries (plan corrections from implementation)

1. **1.4 mechanism replaced.** The plan assumed eliminated includes
   are *absent* from `resolve_events`. Probing showed clang records
   dead-branch includes as unresolved events (text-scan inference,
   `diagnosed=False`) and *diagnoses* live misses
   (`'ghost/missing.h' file not found`). The shipped rule is
   therefore: inferred-only (never diagnosed, never resolved) =
   eliminated; diagnosed = live miss = fatal. `ResolveEvent` gained
   a `diagnosed` field (wire-compatible default; events file gained
   a 4th column, legacy lines tolerated; cache key versioned
   `events-diagnosed-v1` so stale replays cannot satisfy the
   tolerance).
2. **Event evidence quality was the real work.** Three pre-existing
   gaps had to be fixed for clang authority to mean anything:
   (a) batch-wrapper includers keyed records by the joined member
   string, so member directives were invisible — members now scan
   against the wrapper's targets, and includers with no records
   always scan (eliminated includes leave no record);
   (b) diagnostic spellings are bare paths — the written form is
   recovered from the includer's directive scan (`_written_spelling`);
   (c) dedupe keyed `(spelling, includer)` let scan inferences
   shadow resolved/diagnostic events — key now includes `diagnosed`
   and a resolved event replaces an unresolved inference.
3. **1.3 scope discipline shipped as written, with one addition:**
   the suffix rung is gated on multi-segment bracket spellings in
   the gate itself (not left to adapter declaration), because the
   gate owns the suffix index. External-resolved spellings
   (sysroot `-isystem`) are tracked separately (`clang_resolved`)
   so they are never mistaken for eliminated.
4. **1.5 test 4 (containment) is covered indirectly** by the
   existing sysroot attribution tests
   (`test_cpp_declared_attribution.py`), which pin that an
   outside-package `-isystem` header stays EXTERNAL and websearches.
   No separate test was added.
5. **Sizes:** Phase 1 landed at ~430 lines changed (vs ~200
   estimated) — the overage is entirely item 2 (event-evidence
   quality in `clang_cache.py`/`clang_session.py`), which the plan
   had assumed already existed.

- **Phases 2–4: unchanged.** The Phase 1 candidate machinery
  (evidence dirs, suffix index) is in place for Phase 2.2's
  transitive reachability. (Phase 3 as rewritten above: extractor
  completeness only — simdjson's zero-symbol entries stay
  hand-listed.)

## Sequencing, risk, and standing rules

- **Order:** Phase 1 → 2 → 3 → 4. Each phase is independently
  reviewable, testable, and committable; Phase 1's suffix index and
  candidate machinery are reused by Phase 2's transitive reachability.
- **Sizes (approx.):** P1 ~200 lines + tests; P2 ~300 + tests (largest);
  P3 minimal (extractor fix + test only, as rewritten); P4 ~100 + tests.
- **Rejected alternatives:** scope enforcement in the gate (too late —
  parse time already spent; zero-symbol noise is a parse-stage
  problem); a unified project-model object (`ManifestInfo` already
  carries what's needed — extend it); preprocessor re-runs for clang
  authority (session `resolve_events` already exist — reuse).
- **Process (unchanged):** plan approved before implementation; diff
  shown hunk-by-hunk before commit; commit only on explicit approval;
  never amend/squash; no `Co-Authored-By:` trailers. Python: Google
  style, 2-space indent, yapf via `.style.yapf`; Ruff clean with no
  suppression annotations without asking. Tests exercise public APIs
  only — never `_`-prefixed internals. Scratch files live in
  `.chatty/scratch/`.
