# Proper module namespacing: adapter-owned roots for every language

Status: DRAFT for review. This document designs the end state; it does
not describe current behavior. The temporary fallback cited in §2 is the
only shipped change so far.

## 1. Problem in one paragraph

Import-root detection today (commits `ed8802e`, `8190102`, 2026-12-14)
lives where it belongs: inside each language adapter. `LanguageAdapter`
requires a real `package_root`, detects its import roots from the on-disk
package tree in `__init__` (declared → observed → layout provenance), and
`ParseStage` publishes the detected roots/origin on the `PackageRecord`
before persistence, so what is stored is exactly what naming used. Python
implements detection end to end (manifests, self-import evidence, layout
heuristics, `src/`-layout collapsing, shared segment resolver for
`module_prefix`/`local_module_names`/`interpretation`). C++ and
SystemVerilog inherit the empty base (`detect_import_roots` returns
`((), "unknown")`) and therefore have **no adapter-owned notion of where
their namespaces live** — the generic machinery falls back to
path-guessing, which is wrong for both languages.

## 2. Evidence: the ama-riscv e2e3 fixture (2026-12-14)

The first SystemVerilog e2e3 fixture (`ama-riscv` @ `acbb8a4d…`, RTL under
`src/`) exposed the gap immediately:

- Four RTL files (`src/ama_riscv_{dcache,decoder,icache,mem}.sv`) carry
  `` `include "ama_riscv_tb_defines.svh" `` under `` `ifndef SYNT ``
  guards. The header lives in `verif/direct_tb/`, outside `src/`.
- Gate verdicts (persisted `pkg:local:ama-riscv:imports`):
  `ama_riscv_defines.svh`, `ama_riscv_types.svh`,
  `ama_riscv_fpga_defines.svh`, `ama_riscv_tb_types.svh`,
  `ama_riscv_perf.svh` → `INTERNAL`;
  `ama_riscv_tb_defines.svh` → `EXTERNAL_UNRESOLVABLE`, which with
  websearch policy `never` aborts the run (`MissingDependenciesError`).
- Root cause, in code order:
  1. `ImportGate._resolve` local rung finds nothing: SV
     `local_module_names` anchors path chains
     (`verif/direct_tb/ama_riscv_tb_defines.svh` + directory prefixes),
     and the raw spelling `ama_riscv_tb_defines.svh` is none of them.
  2. File-relative rescue (`GateStage`): `SvAdapter.resolve_file_relative`
     returns candidates includer-dir-first, then root-relative, and
     returns the **first candidate unconditionally** — the gate checks
     membership in `parse_results` for that one path only
     (`src/ama_riscv_tb_defines.svh` ∉ `parse_results`; the root-relative
     `ama_riscv_tb_defines.svh` is never tried, and neither exists —
     the real file is `verif/direct_tb/…`).
  3. Lookup-path probe (`resolve_external_source`) looks for a
     *directory* named after the root under lookup paths — the wrong
     shape for a file include, and also misses.
- Temporary shipped fallback (`gate_stage.py`, marked TEMPORARY): if the
  file-relative rescue misses and the raw spelling is a bare filename,
  a unique-basename match within this package's `parse_results` verdicts
  INTERNAL (ambiguous basenames stay external). This unblocks the fixture
  (29/29 e2e3 checks, `connects=0`) but is a heuristic in the wrong layer:
  it guesses from basenames instead of asking the language where its
  includes live. **This fallback must be deleted when §4 lands.**

## 3. Design principle

Directory names are not module names (except in Python, and even there
only by convention). Each language already names its own namespaces:

| Language | Namespace truth | What "root" means |
|---|---|---|
| Python | dotted module paths ↔ filesystem, by language definition | importable top-level segments detected from the tree (done) |
| C++ | `namespace` decls + include search paths (`-I`, `compile_commands`) | include roots: dirs from which quoted/angle spellings resolve (partially done via clang) |
| SystemVerilog | `package`/`module`/`interface` declarations + `` `include`` search paths (filelists, `+incdir+`, `-y` library dirs) | declared-name roots + include search dirs |
| Go (future) | import paths declared in source (`module` directive) | module path prefix |
| Rust (future) | crate names from `Cargo.toml` | crate roots from manifest |
| Java (future) | `package` decls ↔ directory tree by convention/JLS | declared package roots |

Rule: **the adapter declares how its language names things; the generic
pipeline never guesses.** Generic code may only ask adapter hooks
(`detect_import_roots`, `import_roots`, `local_module_names`,
`resolve_file_relative`, `is_builtin_import`, `module_prefix`,
`interpretation`, `lane_key`) and must handle the empty/unknown answer
conservatively (external, lane via adapter), never by inventing a
filesystem convention.

## 4. Target design

### 4.1 Adapter-owned detection (`detect_import_roots`)

Every registered adapter implements detection over the real package tree,
returning `(roots, origin)` with origin ∈ `declared | observed | derived`
(keep `unknown` only for genuinely rootless languages):

- **SV**: roots are *declared names* — every `package` (plus `module`/
  `interface` names for instantiation locality) declared in the tree,
  and the set of directories containing `` `include`` targets (the
  include search dirs, observed). `origin="observed"` when derived from
  declarations, `"declared"` when a filelist/manifest in-tree declares
  `+incdir+` paths.
- **C++**: roots are include search dirs — `include/`-segment and
  leading-`src/` anchors (existing `_include_chain` logic), upgraded to
  `declared` when `compile_commands.json` entries supply `-I` flags.
  Namespace names (`namespace foo`) are observed roots for the indexed
  rung, mirroring SV packages.
- **Python**: done; use as the reference implementation (segment
  resolver shared by naming + locality + interpretation).

Detection stays in `__init__` (validated `package_root`), published by
`ParseStage` onto the record before persistence — no change needed there.

### 4.2 Include resolution is a search-path ladder, owned by the adapter

Replace the single-candidate `resolve_file_relative(raw, including_rel)`
contract with an adapter method that answers *"does this spelling resolve
inside this package, and to which file?"* given the package's file set
(the gate owns existence, per the current docstring's stated division of
labor — keep that, but let the adapter enumerate candidates):

1. includer-directory-relative (C preprocessor quote form; SV `` `include``)
2. workspace/package-root-relative
3. each detected include root (SV: filelist `+incdir+` dirs + dirs
   containing same-basename headers; C++: `-I` dirs / `include/` anchors)
4. unique-basename fallback — **only** as the ladder's last rung, and
   only for bare spellings (this is where today's temporary gate fallback
   moves, adapter-side, where it can be scoped per language)

Contract change: `resolve_file_relative` returns a *tuple of candidates*
(or a new `include_candidates` hook; keep the old hook as a deprecated
shim for one release). The gate tries each candidate against
`parse_results` in order. Multi-segment spellings: C++ pins "not
file-relative" (existing test `test_cpp_directory_spelling_is_not_file_relative`);
SV currently accepts them — the ladder makes both explicit per adapter
instead of divergent by accident.

### 4.3 Preprocessor guards are not dependencies

Structural adapters record includes under `` `ifndef SYNT `` / `#ifdef`
guards unconditionally. Recording should carry the guard context
(`ModuleImports` gains an optional `guarded` group or per-import
annotation), and the gate should treat *guarded* includes as
non-fatal: never EXTERNAL_UNRESOLVABLE, verdict INTERNAL when in-tree,
ignored (no external) when out-of-tree — a synthesis-only or
simulation-only branch the auditor didn't ask about must not refuse the
run. Unguarded misses keep today's behavior. This is recorded-now,
honored-later: first ship the annotation + gate tolerance, then (optionally)
a config to select a guard configuration (e.g. define `SYNT`) when a
user wants synthesis-view indexing.

### 4.4 Name-based locality for declared namespaces

SV `import pkg::*` / `pkg::item` and C++ `namespace` references must
anchor through detected roots (§4.1), not through path chains. Concretely:
`local_module_names` for SV/C++ gains the declared package/namespace
names observed during detection, so the gate's local rung resolves
`import ama_riscv_pkg::*` INTERNAL without the indexed-rung detour, and
`module_prefix` stays empty for SV (declared names are already qualified;
no file-derived prefix — matching C++ today).

### 4.5 Harness honesty (e2e3)

Fixtures must stop hand-feeding subtrees as workspaces when the point is
adapter detection: `workspace` in ground truth should be the *package
root* (`.`) whenever production would bind there, with `prune` used only
for genuinely optional surfaces (documented per fixture, as urllib3
contrib/ already is). The ama-riscv fixture's `workspace: "."` stays;
its YAML counts/headlines get re-curated when §4.2–4.3 land and the
temporary gate fallback (§2) is deleted — the deletion must keep the
fixture green, which is the acceptance test.

## 5. Migration plan (ordered, each step independently reviewable)

1. **SV detection** — `SvAdapter.detect_import_roots`: declared
   package/module/interface names + include-target directories.
   Public-API tests on synthetic trees (nested dirs, guarded includes,
   missing header) in `test_parsing_systemverilog.py`.
2. **Candidate ladder** — new `include_candidates` hook (SV + C++),
   gate tries all candidates; port existing file-relative tests;
   delete the temporary unique-basename fallback from `gate_stage.py`
   (keep the behavior adapter-side as the last rung). Re-run e2e3
   `ama-riscv` — must stay 29/29.
3. **Guard annotation** — SV collector records `ifdef/ifndef` context on
   includes; gate tolerance for guarded groups. Tests: guarded-missing
   → not fatal; unguarded-missing → still fatal offline.
4. **C++ detection parity** — `declared` origin from
   `compile_commands` `-I` dirs; namespace-name anchoring. Re-run fmt /
   abseil / nlohmann-json baselines; re-bless only with source-verified
   diffs.
5. **Fixture re-curation** — ama-riscv YAML revisited (counts, verdicts,
   maybe `workspace` narrowing to a detected root with `prune` for
   `verif/` if TB symbols stop being wanted); README baseline table
   updated in the same commit.
6. **Cleanup sweep** — grep for remaining generic path-guessing
   (directory-prefix locality outside Python, basename heuristics
   outside the adapter ladder); each site either moves behind an adapter
   hook or gets a `docs/`-referenced justification.

## 6. Non-goals

- Full preprocessor evaluation (macro-expanded indexing stays out;
  guards are annotations, §4.3, not a conditional-compilation engine).
- Cross-package SV compilation-unit semantics (`import` resolution
  across packages stays verdict-based, as today).
- Changing Python detection (reference implementation, untouched).
- A new root-detection *framework*: hooks exist; this plan fills them in
  per language.

## 7. Acceptance criteria

- ama-riscv e2e3 green at `workspace: "."` **without** the temporary
  gate fallback (step 2), and still green after guard tolerance (step 3)
  with the `SYNT`-guarded include correctly non-fatal.
- No generic code outside `parsing/<lang>/` contains a filesystem naming
  convention (auditable by grep; exceptions documented).
- Every adapter's `detect_import_roots` covered by public-API tests on
  synthetic trees, including the empty/unknown case.
- Existing e2e3 baselines (attrs/fmt/abseil/…) unchanged or re-blessed
  with per-fixture justification in the README table.
