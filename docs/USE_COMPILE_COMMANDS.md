# Adopting `compile_commands.json` as the default flag source

Status: **IMPLEMENTED (phases 1–3) — parent-side resolution, wire contract,
session/rescue consumption, config surface, fallback tally (§4),
flag-schema cache partitioning (§7), e2e verified on fmt + pybind11
(generated DBs) and a Bazel `rules_cc` workspace (§7b), Makefile
projects via the built-in dry-run generator (§4).**

## 1. Background

`compile_commands.json` is the Clang compilation database: a JSON array
describing, per translation unit, the exact compiler invocation a real build
uses:

```json
[
  {
    "directory": "/work/build",
    "arguments": ["clang++", "-std=c++20", "-I/work/src/include",
                  "-DHAVE_CONFIG_H=1", "-c", "/work/src/foo.cc"],
    "file": "/work/src/foo.cc"
  }
]
```

The `command` key (a single shell-quoted string) is a legacy equivalent of
`arguments`; consumers must accept both.

Every mainstream clang tool (`clangd`, `clang-tidy`, `include-what-you-use`)
reads this file instead of guessing flags, and build systems generate it for
free: CMake (`-DCMAKE_EXPORT_COMPILE_COMMANDS=ON`), Meson (writes it into the
build dir on every setup/reconfigure), Bazel (extractor aspects / `aquery`
post-processing), and wrapper tools `Bear` or `compiledb` for Makefile-based
builds.

Our parser today hardcodes its flags in two independent places and guesses
include roots from the directory layout. This works on the e2e3 fixtures but
is silently wrong for `src/<pkg>/include` layouts, generated headers, and any
header gated behind a config macro (`#ifdef HAVE_CONFIG_H`). Those files land
in the zero-symbol allowlist for *avoidable* reasons. The compilation database
replaces the guesswork with what the project itself says.

## 2. Current behavior (what we replace)

Flags are built child-side, hardcoded, in two sites that can drift:

| Site | Args today |
| --- | --- |
| Session path — `parsing/clang_session.py` (`_parse_wrapper`) | `-x c++ -std=c++17 -I{root} -I{dirname(root)} -ferror-limit=0` + `PARSE_DETAILED_PROCESSING_RECORD` |
| Rescue path — `parsing/clang_ng_backend.py` (`parse_tu`) | `-std=c++17 -I{tu_dir} -I{include_root}` + `PARSE_SKIP_FUNCTION_BODIES` |

Facts that constrain the design:

- The parent never imports libclang. Flags must cross the spawn boundary as
  plain strings inside `ParseRequest` (`parsing/proto.py`); the child builds
  its own backend (`worker._build_backend`).
- `_cache_key` (`clang_session.py`) hashes only
  `[realpath(package_root), clang.__version__, covering_plan]`. Flags are NOT
  part of it. Once flags become data, they MUST be mixed in, or a flag change
  silently reuses stale ASTs.
- System include dirs already come from a real driver probe
  (`clang/gcc -E -v`); they feed `ImportGate` classification only, not parser
  args. That stays.

## 3. Target behavior: flag-source precedence

Per C/C++ package, the flag source is resolved in this order; the first that
yields usable entries wins:

1. **Explicit path** — `indexer.compile_commands: /path/to/compile_commands.json`.
2. **Discovered DB** — searched at `package_root/compile_commands.json`,
   `package_root/build/compile_commands.json`, then one level up
   (`dirname(package_root)`), clangd-style. A DB committed in the source
   checkout is authoritative and cheap: use it.
3. **Generated DB** — none found, so generate one by invoking the project's
   own build system (see §4). The user-facing default: `auto`.
4. **Heuristic flags** — generation impossible or failed, or the DB has no
   usable entries for this package. Exactly today's behavior, unchanged, with
   a tally/log record explaining why.

`indexer.compile_commands: off` short-circuits to step 4 unconditionally.

## 4. Generation (the new default path)

Detection is based on trigger files in `package_root`; each backend runs its
tool into a **scratch build dir outside the indexed tree**:
`<cache_dir>/compile-db/<package_id>/build/`. We never configure in-source; if
a project misbehaves and writes into its own tree anyway, that is a known
limitation (§9).

| Trigger file | Tool | Command sketch | Notes |
| --- | --- | --- | --- |
| `CMakeLists.txt` | `cmake` | `cmake -S <root> -B <scratch> -DCMAKE_EXPORT_COMPILE_COMMANDS=ON -DCMAKE_BUILD_TYPE=None` | Copy the generated `build/compile_commands.json` out of the scratch dir. Generator must be Makefiles/Ninja (default `Unix Makefiles`). Configure-only, no build step. |
| `meson.build` | `meson` | `meson setup <scratch>` | Meson writes `compile_commands.json` at the build dir root natively. |
| `MODULE.bazel` / `WORKSPACE` / `WORKSPACE.bazel` | `bazel-compile-commands` (kiron1) | `bazel-compile-commands -o <scratch>/compile_commands.json` | The converter (apt .deb or GitHub release; MIT) wraps bazel's `aquery` jsonproto: proto parsing, tree artifacts, execroot symlink resolution — we do not shell to bazel directly. It still needs a `bazel` binary on PATH and runs the analysis phase (can fetch external deps; minutes-scale). Entries are execroot-anchored; `_entry_rel`/`_anchor_directory` re-anchor them onto the workspace via the converter's own execroot symlinks. Config-sensitivity caveat: flags reflect the *default* build configuration; `--config` modes are not probed (phase-2 knob). |
| `Makefile` (no CMake/Meson/Bazel) | GNU make (built-in dry-run generator) | `make -Bnkw -j1 --print-directory` | Phase-3 `make_db.generate_make_db`: parses make's dry-run stdout — every recipe printed with variables expanded, none executed, zero build artifacts. Stack of `Entering/Leaving directory` markers gives each entry its `directory` (recursive `$(MAKE)` lines execute even under `-n` and inherit `-nw`, so subdirectories resolve); a leading `cd` scopes its line only; a TU token not consumed by `-o`/`-MF/-MT/-MJ` becomes the entry `file`. Limits: literal (non-`$(MAKE)`) submake lines are printed, not run — their TUs are missed; expansion-time `$(shell ...)` executes (inherent to `-n`, same for compiledb); `LC_ALL=C` is pinned because the directory markers are localized. Validated against `compiledb -n` (same mechanism, cross-check in `tests/python/test_make_db.py`, skipped when compiledb is absent). Any failure (no make, timeout, rc≠0 with no usable output) is soft → `generate-failed`. |

Generation rules:

- **Fingerprint cache.** The generated DB is cached under
  `<cache_dir>/compile-db/<package_id>/` keyed by a fingerprint of the
  project's build definition (hash of `CMakeLists.txt` / `meson.build` /
  included `.cmake` / `Makefile` files' content + mtime). Re-indexing a
  package reconfigures only when the fingerprint changed.
- **Budgets.** Hard wall-clock timeout (default 180s, configurable) and an
  output-size cap on tool output. Exceeding either → kill the tool, delete
  partial output, fall back.
- **Failure is soft.** Missing tool on PATH, nonzero exit, invalid JSON, empty
  DB, or zero entries matching our file list → clean up the scratch dir and
  fall back to heuristic flags. Indexing never hard-fails because of the DB
  path; every fallback records a tally event so the run log says *why* a
  package got heuristic flags. Implemented reason set
  (`parsing/compile_db.py`): `load-failed` (DB unreadable/invalid),
  `no-entries` (DB produced but nothing anchors this package),
  `generate-failed` (no generator, tool failure, unusable output), and
  `groups-capped` (the §5 group budget merged smaller flag-sets). The
  resolver reports at most one cause per call — the final stage's outcome,
  since a bad explicit path masks everything behind it and a missing
  discovered DB is expected when generation runs.
  `IndexPipeline.run()` reports the `(reason, detail)` pairs as
  `compile_db_fallbacks` plus the winning `flag_source`; the CLI re-warns
  them on the run summary and, with
  `indexer.compile_db_fallback_fatal: true`, escalates them into a tally
  failure (exit 1) for deployments that must never index with guessed
  flags. Default is warn-only.
- **Offline rule respected.** Generation runs only local build tools; it never
  fetches anything. Projects whose configure step genuinely requires network
  fail configure → fallback. That is honest.

## 5. Consumption

New module `parsing/compile_db.py` (parent-side; pure JSON + subprocess, no
libclang import) responsible for: locate-or-generate, validate, group,
deliver.

- **Validation.** Accept entries with `arguments` (list) or `command`
  (shell-split with `shlex`, POSIX rules). Resolve each `file` against
  `directory` (absolute path). Skip entries whose file resolves outside
  `package_root` (system paths from a stale absolute-path DB). Deduplicate
  per file: first entry wins, matching clangd.
- **Grouping.** Canonicalize each entry's flag list into a comparable tuple
  (see filter below) and group files by identical canonical flags. Each group
  becomes one wrapper-TU batch stream in the session path — files sharing
  real flags parse together; files needing `-DFOO` never leak defines into
  files compiled without it. Group count is expected to be small (include
  dirs vary per target; abseil-scale projects land in the low dozens). A
  configurable safety cap (default 600) guards against pathological DBs; at
  the cap, extra groups merge into the largest group and the merge is logged
  (a `groups-capped` degradation event, §4).
- **Flag filtering.** From each entry we keep the *semantic* flags — `-D`,
  `-U`, `-I`, `-isystem`, `-iquote`, `-include`, `-std=`, `-target`,
  `-nostdinc`, `-nostdinc++`, `-nostdinc` variants, `-fno-*` (other than our
  own), `-m*` ABI selectors — and drop build-only flags: `-c`, `-o...`,
  `-MF/-MT/-MJ/-MMD/-MP/-MM`, `-g...`, `-O...`, `-Werror` (a warning must
  never abort our parse), sanitizers, linker flags (`-l`, `-L`, `-Wl,...`,
  `-shared`, `-static`), and the input/output file names themselves. The
  exact filter list lives in one function in `compile_db.py` and is unit
  tested.
- **Our structural args stay ours.** `-ferror-limit=0`,
  `PARSE_DETAILED_PROCESSING_RECORD` (session) and
  `PARSE_SKIP_FUNCTION_BODIES` (rescue) are parse *options*, not entries in
  the arg list; they are always applied on top. `-x c++` is still forced for
  umbrella/header chunks; a DB entry's own `-x`/`-std` applies only to files
  whose entry carries them.
- **Files with no DB entry.** Headers and `.inc` dispatchers never appear in
  a DB (only TUs do). They form a *representative group* using the most
  common canonical flag-set in the package's DB. Rationale: package-wide
  defines (`-DHAVE_CONFIG_H`) and include dirs are usually uniform, so this
  fixes config-gated headers without inventing per-header resolution. If the
  DB is empty of TUs, the representative group is just the heuristic —
  identical to today.
- **Rescue path unification.** `parse_tu` looks up the file's group flags
  from the same DB. Both flag sites (`_parse_wrapper`, `parse_tu`) consume
  one shared arg-builder; the two hardcode lists go away and cannot drift.
- **System includes.** DB flags often carry `-isystem /usr/...` etc.; they are
  honored for parsing. The driver probe is unchanged and continues to feed
  `ImportGate` classification.

## 6. Wire contract (`ParseRequest`)

Plain-data additions (strings and ints only, per the child-side rule):

- `group_specs: tuple[tuple[str, ...], ...]` — canonical arg list per group.
- `file_groups: tuple[int, ...]` — parallel to `files`; group index per file.
- `extra_flags: tuple[str, ...]` — rescue requests carry the single file's
  group flags.

The parent computes groups; the child applies them. No libclang objects, no
paths-into-the-child's-filesystem assumptions beyond what `ParseRequest`
already carries.

## 7. Cache invalidation

As implemented, `_cache_key` mixes the canonical flag-groups repr, plus an
optional schema tag supplied on the request:

- `ParseRequest.flags_schema` — `"cdb-v1"` when the request's flags came
  from a compile db, `None` for heuristic/off parses. The tag is folded
  into the key **only when set**: heuristic keys stay byte-identical to
  the pre-flags session, so existing warm caches keep hitting, and a
  future schema bump (`"cdb-v1"` → `"cdb-v2"`) invalidates only the
  compile-commands caches instead of churning every AST cache on disk;
- the flag-groups themselves (`repr(flag_groups)`), so editing the DB (or
  regenerating after a build-definition change) re-parses instead of
  replaying stale ASTs.

Warm runs on unchanged DBs are unaffected. The README e2e3 table must be
re-blessed after this lands (flags change → real parse behavior changes on
fixtures that get a DB).

## 7b. Bazel verification record (2026-12-05)

- Generator row: `MODULE.bazel` / `WORKSPACE` / `WORKSPACE.bazel` →
  `bazel-compile-commands -o <scratch>/compile_commands.json`
  (kiron1 converter v0.22.4; fingerprint now covers `MODULE.bazel`,
  `WORKSPACE*`, `BUILD*`, `*.bzl`).
- Live-validated on a minimal `rules_cc` workspace (bazel 9 + converter
  .deb installed in-container): DB generated, execroot-relative
  entries re-anchored, and the define-gated `greet()` symbol surfaces
  through the libclang rescue path with DB flags (heuristic flags: 0
  symbols for that header).
- Container/CI prerequisites: `bazel-compile-commands` .deb (pinned,
  sha256-verified in `.github/workflows/ci.yml`) + a bazel binary
  (bazelisk). Without either, the row soft-falls back exactly like a
  missing cmake/meson.
- Known caveats: flags reflect bazel's default configuration
  (`--config` modes not probed); `bazel-out/` generated-header include
  dirs may dangle when only the analysis (no build) ran — `_entry_rel`
  re-anchoring keeps the DB usable via the workspace `-I` layout.

## 7a. Phase-1 verification record (2026-12-05)

- Real generated DBs: fmt (52 entries, 0.4s cmake) and pybind11 (56
  entries; needs `python3-dev`, which the container now has). Scratch
  paths are rewritten to the package root before the DB persists
  (`_rewrite_scratch_paths`), so no generated entry dangles after the
  configure dir is removed.
- Representative-group refinement over the doc §5 heuristic: the
  fallback flag-set comes from the TU with the shallowest
  package-relative path (the package's core), because the most-common
  set alone can be an outlier (fmt: gtest test TUs outnumber src/).
- Session parse on the fixtures: fmt 10,003 → 16,900 symbols (+69%),
  pybind11 4,201 → 5,147 (+22%) vs heuristic flags; the gains are the
  config-gated headers (`FMT_HEADER_ONLY`, pybind11's `PYBIND11_...`)
  the heuristic flags could not see.
- `check_cpp_fixes.py --scenario cascade` total_symbols now reads 2324
  vs the stale `CASCADE_TOTAL=2345` bless — reproduced identically on
  pre-change main (environment/toolchain drift, NOT this change). The
  re-bless lands with this doc alignment and is recorded in the README
  e2e3 table (see `check_cpp_fixes.py`).

## 8. Config surface

```yaml
indexer:
  compile_commands: auto      # auto | off | /path/to/compile_commands.json
  compile_db_timeout_s: 180   # generation wall-clock budget
  compile_db_max_groups: 600  # grouping safety cap
  compile_db_fallback_fatal: false  # escalate §4 fallbacks to exit 1
```

Follows the existing `config.py` patterns (env overrides, `overrides_from_specs`,
`config.example.yaml` update). Default is `auto` — the feature is on by
default, per review decision; heuristic fallback keeps every current fixture
working even on machines without build tools. The group cap default ships
at 600 (env `INDEXER_COMPILE_DB_MAX_GROUPS`), matching the code default
documented in §8 of the example config.

## 9. Risks and limitations

- **Configure side effects.** `cmake`/`meson setup` execute project code in
  the scratch build dir; a broken project can fail configure → we fall back.
  We pass `-B` (out-of-source) but cannot guarantee a project never writes
  into its own tree.
- **In-source committed DBs may hold absolute paths** from another machine;
  entries whose resolved file is outside `package_root` are skipped, and if
  nothing usable remains we fall back.
- **Bazel is phase 2** (aquery converter is genuinely more work).
- **Mixed C/C++ packages.** Phase 1 keeps forcing `-x c++`; DB entries for
  `.c` TUs are honored for defines/includes but the language is still forced
  to C++ (our walk's kind map is C++-oriented). Pure-C accuracy is an honest
  gap, listed, not hidden.
- **`.inc` dispatchers and preprocessor shims** stay zero-symbol under real
  flags too; the abseil `allowed_zero_symbols` list does not automatically
  shrink — only entries that were zero *because of missing defines/includes*
  may go green. GT is re-blessed from measured runs, not aspirationally.
- **Large DBs.** Abseil-scale (~1000 TUs) is a few MB of JSON; parse cost is
  trivial. The group cap handles pathological per-file flag explosions.

## 10. Rollout

- **Phase 1 (this change):** `compile_db.py` (locate/generate cmake+meson,
  Bear/compiledb for Makefiles, validate, group, filter), `ParseRequest`
  extension, unified arg-builder consumed by both flag sites, cache-key
  extension, config knobs, fallback + tally events, tests, GT re-bless.
- **Phase 3 (this change):** built-in Make dry-run generator (`make_db.py`)
  replaces the Bear/compiledb requirement for Makefile projects — no build
  is ever run; validated against `compiledb -n` in CI. Indexing-setup
  packaging: the pip `index` extra carries the python-ish tooling
  (`libclang-ng`, `compiledb`); system-natured tools (gcc, clang, make,
  cmake, meson, ninja; bazelisk for Bazel workspaces) follow the
  OS-package path, provisioned explicitly in CI and the README.
- **Deferred:** optional `compile_flags.txt` consumption (clangd's
  single-flag-list convention); Bazel `--config` probing; C-language
  accuracy.

## 11. Testing plan

- `tests/python/test_compile_db.py`: hand-written DBs (both `arguments` and
  `command` forms), path resolution, flag filter, grouping (two files, two
  define-sets → two groups, no cross-leak), representative group for
  header-only packages, fallback on invalid JSON / missing tool / no
  matching entries.
- Public-API parse test: a mini package whose header exposes a symbol under
  `#ifdef FEATURE`; assert the symbol appears with the DB and not with
  heuristic flags — proving defines actually reach libclang through the
  public session entry (no `_`-poking).
- Cache behavior: changing the DB changes the effective flags hash → next run
  re-parses (observable through public parse output), unchanged DB replays
  warm.
- Generation: tiny real CMake and Meson fixture projects, `skipif` no
  `cmake`/`meson` on PATH (same pattern as the existing libclang skips).
  The dev/CI container has cmake 3.31, meson 1.7, ninja 1.12 and bear 3.1
  installed via apt, so the generation path runs for real there; bazel is
  deliberately absent until the phase-2 converter exists.
- `ParseRequest` contract: fields are plain strings/ints; survives deep-copy.
- e2e3: one fixture exercised through the generated-DB path end to end, plus
  the usual cold/warm sweep and GT re-bless.

## 12. Open questions (from review) — resolved

1. Scratch dir location — resolved: inside `package_root`
   (`.compile-db-scratch/`, walked-around by the source loader), since
   `_entry_rel` re-anchors generated scratch paths onto the package
   root anyway.
2. Default timeout 180s and group cap — resolved: shipped 180s /
   600 groups (cap raised after the fmt/pybind11 sweeps showed low
   dozens of groups are normal and headroom is cheap).
3. Phase-1 fixtures — resolved: both (`fmt` CMake generated, `pybind11`
   CMake generated, plus a Bazel `rules_cc` workspace in §7b).
4. Discovered DBs over freshly generated ones — resolved: yes, per §3
   precedence; a stale discovered DB beats a generation cost, and the
   fingerprint gate (§4) governs regeneration only for generated DBs.
