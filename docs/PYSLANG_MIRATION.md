# pyslang migration status

Status record for the migration of SystemVerilog parsing from the
tree-sitter structural adapter to pyslang (the Python bindings for slang).
Written before implementation began, per project process: analysis and
verified findings first, plan approval second, code last.

Option **B** (full slang `Compilation` session) is chosen and
implemented in the working tree (pending review diff + commit approval)
— see §9. §§1–7 below preserve the pre-migration baseline and the
d

> **§10 addendum (post-§9 session):** the final removal of the
> tree-sitter SystemVerilog parser was analysed gap-by-gap against
> pyslang with empirical probes. §10 records every finding, the
> owner-agreed disposition for each, and the concrete implementation
> steps. **§10 is the resume point**: implement from it directly; do
> not re-derive, do not re-litigate settled dispositions without new
> evidence.
decision record as written at decision time; wherever a "today" or
"currently" claim in those sections no longer matches the code, the
implemented state is noted inline and §8/§9 describe the current code.

---

## 1. Pre-migration state (tree-sitter baseline; superseded by §8/§9)

> Baseline at decision time. Current code:
> `SvAdapter.REQUIRES_SESSION_PARSE` is `True`,
> `SESSION_BACKEND = "pyslang"`, and session elaboration is the
> primary path (`parsing/sv/sv_session.py`); the tree-sitter collector
> below remains only as the Q3 syntax fallback and uncovered-file ladder.

- `SvAdapter` (`src/ai_librarian/parsing/sv/sv_adapter.py`) was purely
  structural at baseline: per-file in-process extraction via
  `tree-sitter-systemverilog`, `REQUIRES_SESSION_PARSE = False`,
  `SESSION_BACKEND = None`. (Now: session flags set — see §9.)
- The SV adapter docstring already names the future seam: the adapter's
  `SESSION_BACKEND` (`sv_adapter.py:21`).
- The collector (`src/ai_librarian/parsing/sv/sv_collector.py`, 577 lines)
  is a grammar-shaped walk carrying error-recovery workarounds, notably:
  - `_is_phantom_subroutine` — grammar 0.5.0 misparses
    `typedef function ... cb_t(int);` into an ERROR token plus an
    unterminated declaration (`sv_collector.py:44-46`); pinned by
    `test_typedef_callback_type_is_not_a_phantom_function`.
  - `_bare_calls` — calls the grammar emits as bare tokens
    (`super.new(...)`, `this.m(...)`).
  - SV-specific `normalized_serialization` fork (comment node names
    `one_line_comment`/`block_comment`; `sv_adapter.py:438+`).
  (Record retained: the collector remains in-tree unchanged as the Q3
  syntax fallback and uncovered-file ladder — see §9 — but it is no
  longer the primary SV path.)
- At baseline the collector indexed declarations in **all**
  preprocessor branches: `` `ifdef``/`` `ifndef``/`` `endif`` were
  tracked only as a guard-depth annotation (`_guard_depth` in
  `_visit`); included-file spellings under guards were recorded in
  `ModuleImports.guarded`. (Now superseded: the session elaborates
  exactly one preprocessor configuration — Q5, §8/§9. The structural
  fallback still indexes all branches, but only for files the session
  did not cover.)
- At baseline filelist handling (`declared_source_files`,
  `_declared_include_dirs`) deliberately skipped `+define+`/`+incdir+`/
  option lines. (Now superseded: `_filelist_options()` parses and
  validates both — Q4, §9.)
- e2e fixture `ama-riscv` (tree-sitter baseline): 366 symbols / 160
  edges, `connects=0`; passes 29/29 only via a TEMPORARY
  unique-basename fallback for an `` `ifndef SYNT``-guarded include
  (`scripts/e2e3/README.md:95`). (Session-path re-measurement: 200
  symbols, 176/176 call edges resolved — §8. e2e ground-truth
  re-curation remains a follow-up.)
- `CallEdge` (`src/ai_librarian/models.py:418+`) declares
  `resolved_target` / `declared_path` fields that SV never populated
  at baseline. (Now populated by the slang session from elaboration —
  §8/§9.)
- The graph builder (`src/ai_librarian/indexer/graph.py`) is deliberately
  conservative: unresolved receivers never become edges, because a false
  edge would join unrelated summarization units and poison
  `dependency_tree_hash` (`graph.py:435-441`).

## 2. The motivating defect: macro blindness

Verified by running identical inputs through live `SvAdapter.extract_file`
(at baseline; the structural `extract_file` is retained as the Q3
fallback) and pyslang 12.2.0 syntax trees (scratch probes in
`.chatty/scratch/`):

| Case | tree-sitter (baseline / fallback) | pyslang `SyntaxTree` |
|---|---|---|
| `` `FN(gen_fn)`` generating a function | invisible — only `m`, `m::normal` extracted | `FunctionDeclaration` present inside `m` ✓ |
| `` `MOD(gen_mod)`` generating a module | zero symbols | `ModuleDeclaration gen_mod` ✓ |
| `` `CALL_HELPER`` call site in `initial` | callee defined, no call edge | expanded call expression in tree ✓ |
| `` `TICK`` inside a task | `drv::run` with no calls | expansion present in tree ✓ |

Macro-generated declarations and call sites are invisible to the current
adapter by construction (no preprocessing). This is available from the
**syntax layer alone** — no elaboration required.

## 3. pyslang facts (pyslang 12.2.0, verified empirically in this sandbox)

Environment: Python 3.13.5, Linux x86_64, abi3 manylinux wheel (4.6 MB),
MIT, installs cleanly. Probes: `.chatty/scratch/pyslang_probe*.py`,
`.chatty/scratch/pyslang_macro2.py`, `.chatty/scratch/spanprobe/`.

### 3.1 Two layers

- `pyslang.syntax.SyntaxTree` — parse + preprocess; no binding/elaboration.
- `pyslang.ast.Compilation` — binding, elaboration,
  `getSemanticDiagnostics()`, `getRoot().topInstances`, `freeze()`.

### 3.2 Option wiring

- `CompilationOptions.flags` is a typed `CompilationFlags` enum
  (`IgnoreUnknownModules = 32`, default includes `AllowTopLevelIfacePorts = 8`).
  Assigning plain `int` raises `TypeError`.
- `Compilation` takes options as `Bag([CompilationOptions])`:
  `ast.Compilation(Bag([co]))`. Passing `CompilationOptions` directly
  raises `TypeError`.
- `SyntaxTree.fromText("module m; endmodule\n")` returns **zero members**
  for a single-declaration file; two declarations parse fine. The reliable
  recipe is a fresh `SourceManager` + `fromBuffer(sm.assignText(name, src), sm)`
  per file (always worked in probes).

### 3.3 Unknown modules

- API: `CompilationFlags.IgnoreUnknownModules` — verified: module
  instantiating undefined `vendor_ip` / `unknown_mod #(.W(8))` still
  elaborates `top` as a top instance; with the flag, `hasIssuedErrors`
  becomes `False`.
- Driver: `pyslang.driver.Driver` (`addStandardArgs`, `parseCommandLine`,
  `processOptions`, `parseAllSources`, `runFullCompilation`) accepts
  `--ignore-unknown-modules` — verified "Build succeeded: 0 errors"
  with an undefined `vendor_ip` instantiation. `CommandLineOptions`
  exposes no public `ignoreUnknownModules` attribute by that name.

### 3.4 Serialization

- **Syntax (CST) JSON — bound in pyslang:**
  `SyntaxTree.root.to_json(mode=...)` with
  `CSTJsonMode.{Full, NoTrivia, NoWhitespace, SimpleTokens, SimpleTrivia}`.
  Verified behavior: `NoTrivia` and `SimpleTokens` are
  format/comment-invariant yet token-sensitive; `Full`,
  `NoWhitespace`, `SimpleTrivia` are not invariant.
  ⇒ credible `ast_hash` substrate at the syntax layer.
- **Elaborated-AST JSON — C++ driver only:**
  `--ast-json`, `--ast-json-scope`, `--ast-json-source-info`,
  `--ast-json-detailed-types` are implemented in
  `tools/driver/slang_main.cpp` on `slang::ast::ASTSerializer` +
  `JsonWriter`, dumping `compilation.getRoot()` and
  `compilation.getDefinitions()`, optionally scoped; it refuses to write
  on fatal elaboration errors.
  In the pyslang 12.2.0 wheel these are absent (`ASTSerializer`,
  `JsonWriter`, `ast.stubs` — zero hits in `ast.pyi`/`driver.pyi`;
  `.so` strings: `ignore-unknown-modules` FOUND, all `--ast-json*`
  strings absent). Your verbatim `driver.Driver` snippet with
  `--ast-json` reports "unknown command line argument" and writes
  nothing (verified).
- No `fromJson`/deserialize anywhere in pyslang — no round-trip.
- Consequence: no clang-style elaborated-AST cache via pyslang (§5).

### 3.5 Preprocessing

- `` `ifdef``/`` `else``: only the taken branch appears in the tree
  (verified for both define states).
- Macro-generated declarations materialize (verified, §2).
- Missing `` `include`` (syntax mode): declarations still parsed, one
  diagnostic emitted (verified).
- Broken syntax: members plus diagnostics still produced (verified);
  recovery comparable to tree-sitter.

## 4. Span verification (Option B gate) — PASSED

Multi-file design in `.chatty/scratch/spanprobe/` (`defs.svh`, `leaf.sv`,
`top.sv`; `top.sv` includes `defs.svh` and macro-generates a function).
Recipe: per elaborated `Symbol`, `location` → file + start line;
`symbol.syntax.sourceRange.end` → end line; enumerate via
`root.visit(f=callback)`.

| Symbol | File:lines | Slices to |
|---|---|---|
| `Definition leaf`, `InstanceBody leaf` | `leaf.sv:2..10` | whole module ✓ |
| `Subroutine leaf::incr` | `leaf.sv:3..5` | function body ✓ |
| `Subroutine leaf::tick` | `leaf.sv:7..9` | task body ✓ |
| `Package helpers_pkg` (from included file) | `defs.svh:7..11` | package ✓ |
| `Subroutine helpers_pkg::dbl` (included) | `defs.svh:8..10` | function body ✓ |
| `Subroutine top::gen_fn` (macro-generated) | `top.sv:9..9` | `` `MAKE_FN(gen_fn)`` invocation line ✓ |
| `Subroutine top::local_fn` | `top.sv:11..13` | function body ✓ |
| `InstanceBody top` | `top.sv:4..19` | whole module ✓ |

Properties:

- File attribution is correct by construction — included-file symbols
  report `defs.svh`, not the includer; elaborated instances report their
  definition file (`u_leaf` body is `leaf.sv`). Matches the
  `cursor.location.file` discipline of the C++ path.
- Macro-generated symbols get the invocation-site span — the span a
  reader / `fetch_symbol_source` should land on.
- `Instance` symbols carry only the instantiation line (`top:4..4`);
  the definition span comes from the paired `InstanceBody`.
- Body member lists are not a plain `members` attribute; enumeration is
  via `visit(callback)`, `find(name)`, or `lookupName` from a scope.
  `Definition.visit` yields only the definition itself — members live on
  instance bodies / scopes. A session walk must traverse instance bodies.

Downstream contract reminder: `ExtractedSymbol.start_line/end_line` must
name the definition in the file it claims to live in;
`fetch_symbol_source` slices `[start_line-1:end_line]`, and the summarize
path slices the same span for prompts.

## 5. Caching and invalidation (why no AST cache is acceptable)

- The C++ `clang_cache.py` caches serialized libclang ASTs purely to avoid
  re-parsing unchanged translation units. Correctness rests on `filestamp`
  identity (size, mtime, content hash) plus `flags_schema` — not on any
  elaborated cross-TU graph. Deserialized `is_definition()` can disagree
  with the original parse, so definition-preference keys are replayed
  from a side file. It is a performance optimization with acknowledged
  warts.
- LLM re-summarization is driven by `ast_hash` +
  `summary_input_hash`, backend-agnostic:
  - `ast_hash` = hash of the symbol's own normalized subtree (Python/SV:
    tree-sitter walk; C++ session: `usr_hash`).
  - `Graph.dependency_tree_hash` = SHA-256 over sorted member `ast_hash`es.
  - `summarize._summary_inputs` hashes member `ast_hash`es plus each
    **direct** dependency's `ast_hash` (one hop).
- Chain check `aaa() → bbb() → ccc()`: editing `ccc()` changes `ccc`'s
  hash → `bbb` re-summarizes; `aaa`'s inputs do not include `ccc`, and
  `bbb` is re-summarized first (bottom-up leveling), so `aaa` correctly
  does not re-summarize. The expensive LLM work is protected by one-hop
  invalidation, independent of any AST cache.
- ⇒ For slang: re-elaboration per run is a parse-time cost, not an LLM
  cost. What must stay correct is `ast_hash` and the
  `summary_input_hash` chain, which live above the backend.

## 6. Options considered

### Option A — syntax-layer swap (per-file, `SyntaxTree`)

Keep `REQUIRES_SESSION_PARSE=False`; walk `SyntaxTree` per file; spans
from `SourceRange`; `ast_hash` from CST JSON (`NoTrivia`).

- Pros: fixes macro blindness immediately; preserves per-file degradation
  and incremental behavior; no worker/proto surgery; CST JSON is a
  credible hash substrate.
- Cons: `` `ifdef`` branch loss (at baseline: all branches indexed);
  guarded includes in untaken branches vanish; cross-file
  macro/include context not automatic in a per-file entry point; still
  spelling-level edges (`connects=0` class of problem remains);
  collector rewrite required; comment attachment unverified.
  (Historical assessment for Option A, not taken: comment attachment
  was later verified/implemented via buffer-text harvest — Q9/§8.)

### Option B — full slang `Compilation` session (chosen; implemented — §9)

`REQUIRES_SESSION_PARSE=True`, `SESSION_BACKEND="pyslang"`:
one isolated slang compilation per package via `worker`/`proto`/`executor`
transport, elaborated symbols mapped to `ExtractedSymbol`.

- Pros: macro expansion **and** semantic resolution; populates
  `resolved_target`/`declared_path` (now done by `sv_session.py` —
  §9); attacks the `connects=0` wart;
  `IgnoreUnknownModules` verified; architecture seams already exist
  (`REQUIRES_SESSION_PARSE`, `SESSION_BACKEND`, `session_import_groups`,
  `resolve_backend`, `rescue_fn`, and the SV docstring itself).
- Cons: compile-order/driver burden (filelists skipped
  `+define+`/`+incdir+` at baseline); worker generalization (minimal
  generic seam — implemented, §9);
  definition-vs-instance symbol policy; no pyslang AST cache (acceptable
  per §5, but re-elaboration cost on large corpora unmeasured);
  one-time hash invalidation + e2e re-curation; failure policy decision
  (hard-fail like C++ vs. degrade like the baseline SV path).

### Option C — hybrid (A now, optional Compilation enrichment later)

Syntax swap first; optional `Compilation` enrichment behind
`resolve_backend` to fill resolved edges where elaboration succeeds.

- Pros: captures the macro fix with low risk; semantic prize incremental;
  elaboration success measurable before committing to session semantics.
- Cons: two backend paths + merge rules; hash/identity consistency across
  enriched/unenriched runs; larger test matrix.

## 7. Decisions taken (2026-08, user-approved one at a time)

Option **B** chosen. Eleven questions, asked and answered one at a time;
decisions below are binding for the implementation plan that follows them.

### Q1 — File order fed to slang: manifest verbatim, sorted fallback, NO topological sort

- If a `.f`/`.filelist` manifest with an explicitly ordered list exists,
  use that order verbatim.
- If none exists, use a deterministic sorted order.
- Rationale (verified by probes, §3.5/§4 follow-ups in
  `.chatty/scratch/order_probe*.py`): modules/packages are
  order-INSENSITIVE in slang — a user file fed before its package file
  still elaborates (binder is global at freeze time). A symbol-level
  topological sort (scan defines/uses, sort) is therefore unnecessary
  and would fight legal cyclic module references that slang handles
  natively. The only order-sensitive thing is preprocessor state, which
  Q2's per-file units make cross-file order-independent anyway.
- At baseline `declared_source_files()` (`sv_adapter.py:226-309`)
  discarded manifest order and returned `sorted()`; it now preserves
  manifest order verbatim (sorted fallback when no manifest applies —
  §9).

### Q2 — Compilation units: per-file always (slang default)

- Each file parses with fresh preprocessor state; all trees go into one
  `Compilation`.
- Instantiation checking is UNAFFECTED: binding is global at freeze
  time (definition table from all trees, then instances bound against
  it; unknown modules diagnosed unless `IgnoreUnknownModules`).
  Compilation-unit grouping controls only preprocessor state
  (`` `define``/`` `include`` leakage) and `` $unit``-scope items.
- Verified: cross-file macro via separate trees FAILS in both orders
  (`V=<unset>`, 2 syntax diags) — per-file trees never share macro
  state; cross-file macros work only via `` `include`` (`V=42`),
  cmdline `-D` (`V=42`), or `--single-unit` in define-first order
  (`V=42`). Per-file is the IEEE/slang default and matches
  include-style header fixtures (ama-riscv, UVM).
- Rejected: single-unit always (macro leakage across files; needs a
  define-header-first heuristic without a manifest) and the hybrid
  (same code elaborating differently depending on manifest presence).

### Q3 — Failure policy: best-effort partial + syntax-only fallback

- Use whatever elaboration produced despite diagnostics
  (`IgnoreUnknownModules` makes most incomplete designs elaborable).
- Only if the session crashes in-process (exception) or yields nothing:
  fall back to a syntax-only walk over the same `SyntaxTree`s.
- A hard worker-process death remains a failure payload (fallback
  cannot resurrect a dead child) — unchanged from the baseline.
- Rejected: hard-fail like C++ (too strict for an indexing tool on
  WIP/incomplete repos) and best-effort-without-fallback (transient
  elaboration failure loses the package silently).

### Q4 — Filelist options: parse and consume `+define+` and `+incdir+` now

- In per-file mode (Q2), `+define+` is the ONLY cross-file macro
  mechanism besides `` `include`` — skipping it reintroduces the
  macro-blindness class of bug this migration exists to fix.
- At baseline: `declared_source_files()` skipped both;
  `_declared_include_dirs()` half-recovered incdirs (no `+define+`
  recovery). Now implemented: `_filelist_options()` parses both,
  validates/dedupes, under existing containment rules (no absolute
  paths, no `../` escapes) — see §9.

### Q5 — `ifdef` branches: single configuration only

- Elaborate exactly once, with the `+define+` set from filelists
  (slang defaults where none given). Untaken-branch code (and guarded
  includes in untaken branches) is NOT indexed. Behaviour change vs.
  the baseline (all-branches indexing) — documented here and in §8/§9.
- The Q3 syntax fallback does NOT resurrect untaken branches (same
  preprocessor config); it only rescues crash/empty elaborations.
- Rejected: multi-configuration union (unbounded define-sets, span/body
  conflicts per symbol, murky `ast_hash` semantics) and
  elaboration+raw-syntax sweep (reintroduces the branch bookkeeping
  this migration deletes).

### Q6 — Emitted symbols: definitions only, once per source declaration

- Walk definitions; one `ExtractedSymbol` per source declaration
  (definition span from `InstanceBody` where needed — verified §4).
- Instances/clones are NEVER emitted; they exist only to resolve call
  edges (`resolved_target`/`declared_path`, previously unused
  `CallEdge` fields — this is what attacks ama-riscv's `connects=0`;
  now populated by the session — §9).
- Preserves the baseline identity model (qualified name + file + span) and
  hash stability; no per-instantiation symbol explosion.
- Rejected: per-instantiation clones (multiplies summarization work,
  breaks identity model) and definitions+tops-only (arbitrary subset).

### Q7 — `ast_hash`: CST JSON `NoTrivia` over the symbol's syntax subtree

- Verified format/comment-invariant yet token-sensitive (§3.4); covers
  macro expansion (`SyntaxTree.root` is post-expansion); no walker to
  maintain.
- One-time en-masse SV summary invalidation on migration accepted
  (same cost as any backend swap); stability thereafter is what the
  contract needs (§5).
- Rejected: hand-written slang-CST walker (re-implements the invariant
  walker being deleted) and USR/identity key (body edits invisible —
  breaks the invalidation contract).

### Q8 — Transport design: slang-native inside the SV branch

- User directive (supersedes the options initially offered): "We do
  not care what clang branch does! That is hidden (better be!!) within
  the cpp specific language. We do the best design we can for
  slang/pyslang *within* the SV specific branch."
- Therefore: the slang session is designed natively in
  `src/ai_librarian/parsing/sv/` (own session class, own options/data
  needs); clang/cpp internals are untouched and must not shape the SV
  design. The shared worker gets only a minimal generic routing seam
  (backend discriminator + dispatch); SV-native plain-data fields
  (ordered files, defines, incdirs) are added with defaults so existing
  clang callers are untouched.
- Rejected: full protocol generalization now (touches the proven C++
  path for no SV benefit) and a separate SV worker module (duplicates
  spawn/heartbeat/pool plumbing).

### Q9 — `leading_comments`: reproduced from slang token trivia

- Verified feasible: a declaration's first token carries its preceding
  trivia (`LineComment` + `EndOfLine` on the `module` keyword token —
  `.chatty/scratch/comments_probe3.py`). (Implemented deviation, §8:
  token trivia proved unreliable next to directives, so the session
  harvests comments from buffer text and reuses the baseline
  normalization.)
- Semantics preserved exactly: adjacent-lines-only attachment
  (blank-line gap breaks it), marker stripping, empty string when
  absent. Feeds the summarizer prompt (`summarize.py` Comments block),
  so dropping it would silently degrade summary quality.
- Rejected: consciously dropping (empty under pyslang) and deferring
  to a follow-up (debt that may never be repaid).

### Q10 — Symbol kinds: the baseline set exactly

- Emit only: modules, interfaces, packages, programs, checkers,
  classes, functions, tasks. Everything else elaborated (typedefs,
  enums/structs/unions, DPI, sequences/properties/covergroups,
  variables, ports, parameters) is used for resolution only, never
  emitted.
- Typedef-callback contract unchanged (`typedef function ... cb_t(int);`
  is NOT a function — the spike confirmed slang parses it as a typedef
  and the session suppresses the flattened callback node, §8).
- Rejected: expanded summarizable-kind set (new identity rules per
  kind, broader ground-truth/hash reset) and emit-everything (violates
  Q6 identity model, multiplies summarization cost).

### Q11 — Dependency: `index` extra + lazy import (libclang precedent)

- `pyslang>=12` joins the `index` extra in `pyproject.toml`; imported
  only inside the SV session module in the parse child. Serving-mode
  installs never pull the native wheel.
- Absent pyslang ⇒ loud, clear failure (same contract as C++ without
  libclang). NO fallback is possible: the Q3 syntax fallback is itself
  pyslang-based.
- `tree-sitter-systemverilog` stays a core dependency for now (any
  removal is its own later decision, out of scope here).
- Rejected: core dependency (every serving install pays for a parser
  it never runs; wheel-less platforms break the whole install) and a
  separate `sv` extra (fragments indexing capability vs. the libclang
  precedent).

### Remaining open items (not decisions — implementation-time pins)

- Typedef-callback behavior under slang nodes (spike gate; existing
  test contract must hold under Q10).
- Exact trivia value accessor for comment text (Q9).
- Injecting `+define+`/`+incdir+` and resolving in-memory `` `include``s
  via the manual `Compilation`/`SourceManager` API (spike gate;
  `driver.Driver` is the fallback vehicle if impractical).
- Per-symbol CST `NoTrivia` extraction points and spans for every
  emitted kind (spike gate).
- Elaboration success/time/memory on ama-riscv (+ UVM tree if
  available) vs. tree-sitter baseline (spike gate).
- Wheel coverage for all supported CI platforms (only Linux x86_64 /
  py3.13 verified).

## 8. Verification status / spike gates — RESOLVED (Phase 0 + implementation)

All gates below were answered empirically during the Phase 0 spike
(scratch probes `phase0_probe*.py`, `diag_*.py`) and confirmed by the
implemented session + test suite:

- **Trivia accessor (Q9):** `Trivia.getRawText()` carries comment text,
  but slang folds comments adjacent to directives into directive trivia
  (token-stream harvest misses them). Implemented instead by harvesting
  comments from buffer text with shared normalization
  (`normalize_cpp_comment` + `preceding_block` adjacency) — semantics
  identical to the legacy collector.
- **Typedef-callback:** slang parses `typedef function ... cb_t(...);`
  into a `TypedefDeclarationSyntax` plus a *flattened sibling*
  `FunctionDeclarationSyntax` named `cb_t` (parent is the compilation
  unit, typedef's own name token slices empty). Suppressed positionally
  (fn span starts inside a typedef span). Known slang 12.2 limitation:
  parser recovery swallows the declaration *following* a CU/package-level
  `typedef function ...;` when the typedef comes first — documented in
  the session tests; not a parser-options knob (`ParserOptions` exposes
  only language version + recursion depth).
- **`+define+`/`+incdir+` injection:** `PreprocessorOptions.predefines`
  via `Bag([PreprocessorOptions()])` to `SyntaxTree.fromBuffer`; verified
  `ifdef` branch selection. Includes resolve via `addUserDirectories`
  (per-dir calls) against on-disk files; buffer-name form is inert.
- **In-memory `` `include `` collision:** files pulled in via `` `include``
  auto-assign their buffer; the session reuses the existing buffer
  instead of re-assigning (ama-riscv hits this for
  `verif/direct_tb/ama_riscv_tb_defines.svh`).
- **Emission enumeration:** elaborated `visit()` from the root reaches
  only compilation-unit scopes; definitions enumerate via
  `getDefinitions()`/`InstanceBody` (definition span), packages via
  `getPackages()`, classes via `getCompilationUnits()`. Macro-generated
  subroutines surface in the CST (child of the invocation site) — the
  syntax pass emits them; elaboration supplies containers + call
  resolution (`CallExpression.subroutine`). Out-of-class definitions
  carry `ScopedNameSyntax` names → `method` of the leading segment.
- **ama-riscv measurement:** 200 symbols (88 modules, 98 functions,
  12 methods, 2 classes) vs 179 tree-sitter symbols; **176/176 call
  edges resolved** (vs `connects=0` baseline — the Q6 payoff); 134/151
  `` `include ``s resolved (17 genuinely absent/guarded); 0.72s wall
  (tree-sitter baseline 0.20s over the same 76 files — acceptable).
  Branch-loss delta (Q5 single-config) is subsumed by these counts;
  e2e ground-truth re-curation remains an e2e3 follow-up.
- **Wheel coverage:** pyslang 12.x ships one `cp311-abi3` wheel per
  platform — Linux x86_64/aarch64, macOS arm64/universal2, Windows
  amd64 — covering all supported CI platforms (no musllinux or
  free-threaded builds; documented in `pyproject.toml`).
- **Missing-include evidence:** slang assigns an empty placeholder buffer
  (empty name) — resolved only on a non-empty `getRawFileName(buffer.id)`.

## 9. Process state

- **Status: implemented and committed** (owner approved committing
  the current state; see "State at commit time" below). If you are
  reading this in a later session, this section is the resume point.
- **Implemented files:** `parsing/sv/sv_session.py` (new slang
  session: per-file trees → one `Compilation` with
  `IgnoreUnknownModules`; elaborated containers + CST subroutines;
  `resolved_target`/`declared_path` from elaboration; CST `NoTrivia`
  `ast_hash`; buffer-text `leading_comments`),
  `sv_adapter.py` (session flags, manifest order, `+define+`/`+incdir+`
  parsing, `session_import_groups`), `parsing/proto.py` (backend
  discriminator + SV fields), `parsing/worker.py` (dispatch seam),
  `indexer/parse_stage.py` (per-backend capability + mixed-package
  merge), `pyproject.toml` (`pyslang>=12` in `index` extra), tests
  (`tests/python/test_sv_slang_session.py`, flip assertion update).
  The tree-sitter collector remains as the Q3 syntax fallback and the
  uncovered-file ladder.
- All probe scripts live in `.chatty/scratch/` (`pyslang_probe*.py`,
  `pyslang_macro2.py`, `pyslang_json*.py`, `spanprobe/`,
  `order_probe*.py`, `comments_probe*.py`, `topo_probe/`,
  `phase0_probe*.py`, `diag_*.py`, `smoke_*.py`).
- Remaining follow-ups (not blockers): e2e3 ama-riscv ground-truth
  re-curation; UVM-corpus elaboration measurement; `tree-sitter-systemverilog`
  dependency removal (own later decision per Q11).
- **Resume here (next session):** (1) confirm HEAD is the pyslang
  session commit (`git log --oneline -3`); (2) re-run the full suite —
  expect 966 passed / 52 skipped on this machine — plus
  `ruff check src tests` clean; (3) pick up the follow-ups above,
  starting with e2e3 ama-riscv ground-truth re-curation (the 176/176
  resolved-edge figure in §8 is the number to re-verify once the
  fixture is re-curated against the session path).
- **State at commit time:** branch `main`, parent commit `a294d72`;
  8 modified + 2 new files, `parsing/cpp/` and `parsing/python/`
  untouched; `.chatty/` is gitignored, so the scratch probes and the
  ama-riscv clone (`.chatty/scratch/e2e3/repos/ama-riscv`, 76 files)
  are NOT in git — re-clone/regenerate if absent tomorrow. Tests at
  commit: 966 passed / 52 skipped; Ruff clean; C++ tree diff-empty.
- **Getting the session path to actually run:** install the `index`
  extra (`pip install -e '.[index]'`, pulls `pyslang>=12`); without it
  `parse_stage` falls back to the structural ladder by design — if SV
  results suddenly look tree-sitter-shaped, check `pyslang` is
  importable in the worker child before debugging the adapter.

---

## 10. Removing the tree-sitter SystemVerilog parser (post-§9 session)

> **Status: ANALYSIS COMPLETE, IMPLEMENTATION NOT STARTED.** This
> section is the complete handoff record of the analysis session that
> followed §9. It exists so a fresh session can implement the removal
> without re-deriving anything. Read §10.1–§10.3 for the current code
> inventory, §10.4 for the five verified gaps between the tree-sitter
> parser and pyslang with the owner's disposition for each, §10.5 for
> the consumer evidence behind those dispositions, and §10.6–§10.8 for
> the concrete implementation plan, test plan, and verification steps.
>
> **Process reminder (still in force):** analyse → detailed plan →
> owner approval → implement → show diff hunk-by-hunk → commit only on
> owner approval. No amend/squash. No `Co-Authored-By:` trailers.
> Python: Google style, 2-space indent, yapf via `format_file` with
> `.style.yapf`; Ruff must be clean — never silence Ruff with
> annotations without asking. Tests exercise public interfaces only
> (no `_`-prefixed internals). Temporary scripts go to
> `.chatty/scratch/` only.
>
> **Git state at time of writing:** branch `main`, HEAD
> `c7ec145 feat(sv): pyslang Compilation session replaces structural
> extraction`, preceded by `a294d72 test: remove never-passing SV
> guarded-missing pin` and `70cc77d docs: pyslang migration status and
> Option B decisions`. Working tree clean except this doc. Baseline
> test state recorded at §9 commit: 966 passed / 52 skipped, Ruff
> clean. **Re-measure the baseline before changing code** (§10.8
> step 0).

### 10.1 What the tree-sitter SV parser is today (verified inventory)

The tree-sitter SystemVerilog parser is **not** the primary path any
more, but it is still live code with exactly two production call
sites. Verified by outline + grep against HEAD `c7ec145`.

**Removal candidates (delete):**

- `src/ai_librarian/parsing/sv/sv_collector.py` — whole file, 672
  lines by outline (module docstring; `_DECL_KINDS` kind map;
  `_SUBROUTINE_TERMINATORS`; `_COMMENT_NODES` at :56 =
  `frozenset(("one_line_comment", "block_comment"))`; helpers
  `_decl_name` :59, `_prototype_name` :92, `_class_scope_name` :114,
  `_signature` :138). Class `_Collector` :154 with `__init__` :157,
  `walk` :171, `_visit` :176, `_declaration` :225,
  `_is_phantom_subroutine` (phantom-subroutine suppression),
  `_prototype` :340ish (body-less DPI/`extern` rows),
  `_package_import` :390ish, `_subtree_calls` :407,
  `_append_classified` :431, `_instantiation_edges` :441,
  `_calls_in` :493, `_bare_calls` :509, `_classify_call` :541.
  Its **only** consumer is `sv_adapter.py` (import at :54:
  `from ...sv_collector import _COMMENT_NODES, _Collector`). No
  test imports it. Direction is one-way: adapter → collector →
  `base`/`comments`/`models`.
- `src/ai_librarian/parsing/sv/sv_adapter.py` tree-sitter parts:
  - :54 import of `_COMMENT_NODES, _Collector` (see above).
  - `normalized_serialization` :563 — a faithful copy of the base
    walk with SV comment node types (`one_line_comment`,
    `block_comment`) added to the skip set; exists **only** so the
    tree-sitter path can hash symbols. The slang session hashes via
    `_cst_hash` (CST `NoTrivia` JSON, `sv_session.py:149`), so this
    fork has no remaining user once `extract_file` goes.
  - `extract_file` :591 — encodes content to bytes, lazy-parses
    with tree-sitter, builds `_comment_index`, runs
    `_Collector.walk`, returns
    `ParseResult(symbols, ModuleImports(sv_include/sv_import/
    bindings/guarded), ModuleHeader(import_lines/bindings/
    constants), backend="tree_sitter")`. Purely structural,
    single-file, no resolution.
  - `_comment_index` :641 — tree-sitter comment-node scan feeding
    the collector's leading-comment attachment.
  - `_Language` :657–672 + module-global `_LANGUAGE` — lazy loader
    importing `tree_sitter_systemverilog.language()`. **This is the
    only `tree_sitter_systemverilog` import in the tree.**
- `pyproject.toml:27` — `"tree-sitter-systemverilog>=0.5"` in core
  `[project] dependencies` (alongside `tree-sitter>=0.22`,
  `tree-sitter-python>=0.23`, `tree-sitter-cpp>=0.23` — the Python
  and C++ deps **stay**). `pyslang>=12` is in the `index` optional
  extra (line ~55) with a comment noting cp311-abi3 wheel coverage
  and lazy child-only loading.

**The two production call sites** (both in
`src/ai_librarian/indexer/parse_stage.py`; these are the *only*
places `SvAdapter.extract_file` can still run in production):

1. `_walk_and_parse` (:725–786), else-branch at :761–762:
   `result = adapter.extract_file(rel, source_text,
   package_root=self._workspace)`. Reached for every in-scope
   dispatchable file the slang session produced **no symbols for**
   (`rel in by_rel` is False). Note the session *cover* already
   includes all in-scope SV files — files reach this branch because
   elaboration+CST yielded zero symbols for them (e.g. elaboration
   -empty broken files), not because they were excluded from the
   session.
2. `_parse_admitted` (:618–643), at :631: same `extract_file`
   call. Reached for reachability-admitted files
   (`_admit_reached` :529) — files outside the declared surface
   pulled in transitively (classic case: an `.svh` included by a
   filelisted `.sv` but not itself in any filelist). These files
   were **never** in the session cover, so slang never saw them.

**Already slang-native (the replacement machinery exists):**

- `SvAdapter.REQUIRES_SESSION_PARSE = True`,
  `SESSION_BACKEND = "pyslang"`, `SESSION_MODULE = "pyslang"`
  (`sv_adapter.py:108–113`).
- `run_slang_session` (`sv_session.py:765`) — per-file syntax trees
  → one `Compilation` with `IgnoreUnknownModules`; merged outcomes
  via `_merge_outcomes` for mixed cpp+sv packages. Missing pyslang
  is a **hard fail** in `parse_stage.run` (`_session_capable`
  :63, `_slang_available` :50 via `importlib.util.find_spec` —
  parent never imports pyslang). **Erratum for §9:** the §9
  runbook line "without it `parse_stage` falls back to the
  structural ladder by design" is **stale/false** — corrected by
  this section; the implementation step (§10.6) fixes the §9 text.
- `_collect_syntax` (`sv_session.py:515`) + `_emit_cst` (:591) —
  the slang CST syntax walk. Already merged under elaboration as
  the Q3 rescue (`run_slang_session` :853–861): if elaboration
  yields nothing, the whole session falls back to syntax emission;
  otherwise syntax symbols merge in as a macro-pass supplement,
  deduplicated by `_Emitter` (:302) body-preference. Broken-syntax
  files survive through this path without raising (pinned by
  `test_broken_syntax_falls_back_without_raising`).
- `_attach_calls` (:640) — elaborated second pass attaching
  resolved `CallEdge`s (`resolved_target`/`declared_path`
  populated) to the nearest enclosing emitted symbol. This is what
  fixed ama-riscv's `connects=0` for session-covered files (§8).
- `parse_stage._session_parse_for` (:361) — per-backend isolated
  parse; `_sv_manifest_order`/`_order_sv_files` (:72/:85) order SV
  files by filelist; `ParseRequest(backend="slang", defines=…,
  sv_include_dirs=…)` is the existing wire shape
  (`parsing/worker.py:65,100–101` → `run_slang_session`).
  `_rescue_parse` (:446) is the C++-rescue precedent for a
  single-file worker dispatch — the model for option B plumbing
  discussed in §10.6.

**Keep untouched in `sv_adapter.py`** (the import grammar / scope
hooks the gate and session wiring consume; none of these touch
tree-sitter):

- `session_import_groups` :116 (session spellings →
  `sv_include`/`sv_import` groups; registry-enforced for
  session-backed adapters, `base.py:653`).
- `is_builtin_import` :142 (`std`, `uvm_pkg` → KNOWN).
- `import_roots` :154.
- `detect_import_roots` :170 + regex `_declared_names_in` :65
  (declared package/module/interface names, **not** tree-sitter —
  pure text scan; this is why `local_module_names` survives).
- `local_module_names` :198.
- `include_candidates` :217 (file-relative + filelist incdir
  ladder used by `_admit_reached`).
- `declared_source_files` / `declared_defines` /
  `declared_include_dirs` (filelist parsing feeding
  `_sv_manifest_order` and `_session_parse_for` defines/incdirs).
- `interpretation` :533 (instantiation/import snippets for fetch).
- Class attrs :102–113: `LANGUAGE_NAME="sv"`,
  `EXTENSIONS=(".sv", ".svh", ".v", ".vh")`,
  `IMPORT_GROUPS=("sv_include", "sv_import")`, `MANIFEST_KINDS=()`,
  `BUILTIN_ROOTS=frozenset(("std", "uvm_pkg"))`.

**C++ / Python context (do not touch):**

- `CppAdapter.extract_file` is a live **cascade**: tree-sitter
  structural first (`cpp_walk._extract_structural` :23), libclang
  rescue only for *suspect* results (`_is_suspect` :60 — zero
  symbols on coded file, or bogus-`namespace`-function mark from
  macro-opened namespaces) via `rescue_fn` → `_rescue_parse`.
  Tree-sitter CPP is retained deliberately as fast first stage and
  degraded-mode result. **SV is the inverse**: session is
  mandatory, `extract_file` is never a first stage and consumes no
  rescue. Deleting SV's does not imply anything for C++.
- `CppAdapter.DECLARED_FILE_ATTRIBUTION = True` (`cpp_adapter.py:169`);
  base default `False` (`base.py:164`); consumed at
  `gate_stage.py:357`. SV currently inherits `False` despite the
  session emitting `declared_path`. **Decision: leave `False` in
  the removal change** (keeps the diff scoped to tree-sitter
  removal); flipping it is a separate, test-pinned change.
- Python's `extract_file` (tree-sitter-python) is untouched and
  unrelated.

**Docstrings that become false on removal** (must be rewritten as
part of the implementation, §10.6 step 4):

- `sv_adapter.py` module docstring (describes tree-sitter
  extraction + plain/attribute/dynamic call classification as the
  adapter's behaviour).
- `parsing/sv/__init__.py` ("the tree-sitter structural collector
  (``sv_collector``) remains as the syntax fallback for files the
  session cannot cover").
- `parse_stage.py` comments mentioning "structural ladder" /
  "per-file rescue ladder" for SV (:4 docstring, `_rescue_parse`
  docstring :449–460 area, `_walk_and_parse` docstring
  "everything else goes through its adapter" :725).
- §9's stale runbook line (above) and §1's baseline blockquote
  ("remains only as the Q3 syntax fallback and uncovered-file
  ladder") — historical sections keep their text; add a pointer,
  don't rewrite history. §9's *current-state* claims should be
  corrected.

### 10.2 How the tree-sitter path behaves (baseline semantics)

For the gap analysis the following tree-sitter behaviours were
verified directly in `sv_collector.py` and by running
`extract_file` on fixtures (probes in §10.4):

- **Symbols:** one `ExtractedSymbol` per declaration, syntactically
  scoped (`module::func`, class members → `method`, out-of-class
  `drv::run` → `drv::run`); kind map `program/checker/config →
  class`, `task → function/method`; signature = header text to
  first `;`, whitespace-collapsed, capped at 120 chars
  (`_signature` :138, cap pinned by
  `test_signature_caps_at_120_chars`); phantom-subroutine
  suppression (`_is_phantom_subroutine` — unterminated
  `function_declaration` from the typedef-callback grammar quirk,
  `_SUBROUTINE_TERMINATORS`); body-less DPI/`extern` prototypes →
  `has_body=False` rows (`_prototype`, `_PROTOTYPE_NODES` includes
  the DPI import node); DPI **exports** create no symbol (the SV
  definition is collected normally); leading comments attached via
  adjacent-lines rule; `ast_hash` via the SV-forked
  `normalized_serialization` (pre-order node types + leaf text,
  SV comment types skipped — formatting/comment edits invisible,
  token edits visible).
- **Call edges (textual, unresolved):** per-declaration subtree
  walk (`_subtree_calls` :407 — nested owners collect their own;
  module-scope procedural calls belong to the enclosing
  declaration). Instantiations → one edge per `hierarchical_instance`
  (`_instantiation_edges` :441: `receiver=instance, callee=type,
  kind="plain"`; anonymous instantiation → single receiver-less
  edge per docstring — see gap #3 probe caveat).
  `subroutine_call` classification by segment text
  (`_classify_call` :541): 1 segment → `plain`, 2 → `attribute`,
  >2 → `DynamicCall`. `_bare_calls` :509 catches grammar-bare
  `super.new()`/`this.m()` in constructors. **No**
  `resolved_target` — spelling-level only; works even when the
  target doesn't exist.
- **Imports:** `` `include "x.svh" `` spellings recorded from
  **all** preprocessor branches (the collector never evaluates
  guards), deduplicated; `guarded` annotation for spellings under
  `` `ifdef ``/`` `ifndef `` via `_guard_depth` tracking in
  `_visit` :176 (`elsif`/`else` keep depth, `endif` decrements);
  `import pkg::*` / `import pkg::item` spellings (`_package_import`
  :390); `ModuleHeader(import_lines=…)` built from import lines
  (its `bindings`/`constants` lists are initialized but **never
  appended to** — always empty in practice;
  `collector.bindings`/`constants` have no append sites).
- `module_header` consumer: `summarize.py` module-context block
  (LLM prompt context, `summarize.py:36,190,679`) — prompt-quality
  nicety, not correctness.

### 10.3 What pyslang does today (session + syntax walk)

Two slang paths exist in `sv_session.py`, both already in
production for session-covered files:

- **Elaborated** (`_collect_elaborated` :330 + `_attach_calls`
  :640): one `Compilation` per package (manifest order, filelist
  defines/incdirs via `PreprocessorOptions.predefines` +
  `addUserDirectories`, `IgnoreUnknownModules`). Containers
  (module/interface/package/class/program/checker/config) emitted
  via `emit_symbol`; subroutines emitted from CST-declared bodies
  (`FunctionDeclarationSyntax`/`TaskDeclarationSyntax` in
  `_CST_KINDS` :46–55 — **but** the elaborated `Subroutine` branch
  in `cb` (:414) deliberately defers to the CST pass: "emitted by
  the CST pass"). Same kind vocabulary as tree-sitter
  (`_definition_kind` + `_CST_KINDS`), same 120-char signature rule
  (`_signature_of` :141), spans from definition syntax, `ast_hash`
  = SHA-256 of CST `NoTrivia` JSON (`_cst_hash` :149), same
  leading-comment adjacency semantics (buffer-text harvest,
  `normalize_cpp_comment` + preceding-line adjacency — Q9).
  **Strictly better than tree-sitter:** real preprocessor (defines
  select branches, verified by `test_define_selects_ifdef_branch`),
  macro-generated bodies materialize (`_collect_syntax` macro-pass
  supplement + elaborated visibility;
  `test_macro_generated_function_materializes`), included-file
  symbols attribute to their defining file
  (`test_included_file_symbols_attribute_to_defining_file`). Call
  edges carry `resolved_target`/`declared_path` from real
  resolution (§8/§9: ama-riscv `connects` payoff), hierarchical
  calls resolve through instances (`u_leaf.f()` → `leaf::f`).
  Stub/unresolved targets are skipped (`_is_stub_target` :114).
- **Syntax-only CST** (`_collect_syntax` :515, `_emit_cst` :591):
  mirrors the collector's declaration walk over pyslang's CST —
  same kind map, scope from `parent` chain (`_cst_scope_parts`),
  typedef-phantom suppression (`_is_typedef_fn` :292 parent-chain
  check + `_inside_typedef` :573 start-containment over
  `TypedefDeclarationSyntax` spans), has-body via
  `_cst_has_body` :278 (last-token `EndFunctionKeyword`/
  `EndTaskKeyword` check). Emits `calls=(), dynamic_calls=(),
  keywords=(), has_body=…`. `_Emitter` (:302, key =
  qualified+rel+start_line) merges elaborated/CST twins with
  body-preference: a body-bearing symbol replaces a body-less
  twin under the same identity (:312–321).

**Structural difference that drives the whole removal design:**
the slang session is *per-package, disk-based, child-process-only*
(parent never imports pyslang — isolation pinned by
`test_parent_never_imports_pyslang`, subprocess arm). Tree-sitter
`extract_file(path, content)` is in-process and content-based.
Any tree-sitter replacement for the two ladder sites must dispatch
through the worker (`ParseRequest(backend="slang", …)` →
`serve`), exactly as `_rescue_parse` does for C++ single files.

### 10.4 The five gaps — evidence and owner dispositions

Method: each gap was probed empirically (both parsers, public
interfaces only — `SvAdapter.extract_file` vs
`worker.serve(ParseRequest(backend="slang"))`, mirroring
`test_sv_slang_session.py`) plus raw-pyslang CST/elaboration dumps.
Scratch probes live in `.chatty/scratch/` (`compare_sv_parsers.py`,
`gap1_typedef.py`, `gap2_prototypes.py`/`gap2_calls.py`/`gap2_raw*.py`,
`gap3_instances.py`, `gap4_dynamic.py`, `gap5_guarded.py` + outputs)
— **scratch is not committed; recreate from the fixtures below if
absent** (fixtures are reproduced verbatim in each sub-section).

**Head-to-head baseline (7 fixtures, treesitter vs single-file
slang session):** identical symbol sets (name/kind/body) on 6/7;
pyslang resolves call targets tree-sitter leaves blank. Differences
cluster into exactly the five gaps below. Broken-syntax fixture:
both survive identically (no raise; slang via `_collect_syntax`).

#### Gap #1 — `typedef function` recovery swallows the following declaration → ACCEPT + DOCUMENT

Fixture (verified, 8 placements probed):

```systemverilog
module m;
  typedef function void cb_t(int x);
  function int f1();
    return 1;
  endfunction
endmodule
```

Tree-sitter: `m`, `m::f1`. Slang session: `m` only — **`f1` lost**.

Probe results: typedef **first in its scope** ⇒ the declaration
immediately following it vanishes, in every scope: CU level
(following *module* lost; CU probe with two following modules lost
**both** — see mechanism), inside module, inside package, inside
class (`C::f1` lost). Typedef after a declaration ⇒ preceding
declarations fine, the one after the typedef still eaten.

Mechanism (raw CST probe, `SyntaxTree.fromText` + `members` walk):
slang 12.2 splits `typedef function void cb_t(int x);` into a
truncated `TypedefDeclarationSyntax [12..20]` (just the `typedef`
token span) plus a **sibling** `FunctionDeclarationSyntax
[20..106]` that starts right after the typedef keyword and
*swallows everything to the end of the enclosing scope* (at CU
level: `[8..65]`, past EOF at 55). The sibling carries name
`cb_t`; both our walks must suppress it, and do (`_is_typedef_fn`
parent check is insufficient alone — parent is not the typedef —
hence `_inside_typedef` start-containment). But slang creates
**no** `f1` symbol node in elaboration (AST built from the same
mangled CST), and in the syntax walk `f1` exists only *inside*
the phantom's span, so suppressing the phantom loses `f1`.
Tree-sitter handles this cleanly by grammar design
(`_is_phantom_subroutine` detects the unterminated declaration,
emits nothing for it, following declaration parses normally).

Diagnostics: 3 per probe case. `ParserOptions` exposes only
language version + recursion depth — **not a knob**.

Impact: callback typedefs (`typedef function ... on_done_t(...)`)
are idiomatic in UVM-style code, commonly at package scope above
their users — exactly the losing placement. Blast radius = the
one declaration after the typedef (CU case: everything after, due
to span-to-EOF).

Fixability: (a) accept+document — **owner decision**; (b) textual
pre-pass rewriting `typedef <ret> function/task ... name(args);`
into a slang-sane form before tree building — delicate,
preprocessor-interaction-prone; (c) post-hoc CST repair —
speculative/fragile. (b)/(c) rejected for this change.

Test note: existing `test_typedef_callback_is_not_a_function`
(`test_sv_slang_session.py:116`) already works around this by
placing the typedef *after* the module (records the limitation in
its comment). Implementation step: extend that comment/doc to
cite gap #1 as accepted-known; do **not** add a failing-case test
asserting `f1` loss as desired behaviour — pin only that `cb_t`
itself is never emitted as a function across placements.

#### Gap #2 — DPI-C / `extern` prototypes emit no symbol row → FIX IN SLANG CST PASS

Fixture (verified, 9 placements probed):

```systemverilog
module top;
  import "DPI-C" function int c_helper(int x);
  function int caller();
    return c_helper(1);
  endfunction
endmodule
```

Tree-sitter: `top`, `top::c_helper` (`function`,
`has_body=False`, sig `function int c_helper(int x)`),
`top::caller` with plain unresolved edge `caller → c_helper`.
Slang: `top`, `top::caller` — **`c_helper` row missing**; the
call edge exists (resolved `top::c_helper`) but is attached to
`top`, not `top::caller` (pre-existing `_attach_calls` ownership
behaviour — container owns module-scope calls; see §10.5).

Placements probed: DPI import (function/task, `context`, `pure`)
in module/package/class/CU; `extern` in class lone and with
out-of-class definition; DPI export; cross-scope caller
(`p::c_helper` called from `top`).

Tree-sitter: `_prototype` emits `has_body=False` rows for DPI
imports and `extern` method declarations; DPI exports emit
nothing (definition collected normally — slang agrees).

Raw slang probes (why it's our omission, not slang's):
slang **does** create the symbols — elaborated dumps show
`SubroutineSymbol c_helper` (module instance body), `c_task`
(package, visible from CU walk), `ef`/`cm` (classes); CST shows
`DPIImportSyntax [14..58]` inside `ModuleDeclarationSyntax`, and
`ClassMethodPrototypeSyntax` for `extern`. The loss is emission
policy in two places:

1. `_collect_elaborated.cb` Subroutine branch (:414) returns
   early ("emitted by the CST pass") for *all* subroutines.
2. `_collect_syntax` only recognizes `_CST_KINDS` — which contains
   `FunctionDeclarationSyntax`/`TaskDeclarationSyntax` but **not**
   `DPIImportSyntax` or `ClassMethodPrototypeSyntax`. Hence: DPI
   imports in module/package/CU and lone `extern` methods are
   never emitted.
3. In-class DPI import is the exception that proves the rule:
   slang flattens it into a real `FunctionDeclarationSyntax`
   inside the class (CST pass emits it) **plus** a synthetic twin
   with `syntax=None` (dropped by our `syn is None` guard) — so
   the row accidentally exists but with `has_body=True` from the
   phantom body. Tree-sitter correctly reports `False`. The
   elaborated probe showed `cm` twice: one
   `FunctionDeclarationSyntax`-backed, one `syntax=None`.

**The C++ precedent (decisive; owner raised it explicitly).**
C++ already solved exactly this shape. `has_body` semantics
(`models.py:589–594,652–669`): `has_body=False` is meaningful only
for `method`/`function` — a *declaration* awaiting its definition.
`CppAdapter.extract_file` marks body-less prototypes
(`cpp_walk.py:133` free-function prototypes, `:199` docstring,
`:396` "Body-less by construction: this is a declaration"), and
`merge_header_and_impl` (`cpp_adapter.py:506`) pairs them at
package level. Its docstring contract, verbatim in substance:

> Unpaired body-less declarations (no definition in the package,
> ambiguous overload sets) **survive as their own symbols**.

Owner's framing, verbatim in substance: *"For C++, if there is a
body then you merge the prototype with the body, so you have just
one symbol. If there is no body, you keep the prototype as a
symbol, because you need to provide a summary for it."* That is
the general rule the owner wants applied to SV: **one row per
identity; body-bearing row wins when a definition exists in the
package; a genuinely unpaired body-less declaration keeps its own
row** (it is still summarizable from its declaration slice —
signature + leading comments — and still the graph node calls
land on; see §10.5 for why this survives the owner's own
"describability" criterion, and the honest limits of that claim).

SV implementation mapping (no new pairing pass needed):
`_Emitter.emit` (:312) already implements body-preference —
a body-bearing symbol replaces a body-less twin under the same
identity (qualified+rel+start_line). The fix is therefore:

- Add `DPIImportSyntax` and `ClassMethodPrototypeSyntax` to the
  CST emission set in `_collect_syntax` (kind `function`/`task` →
  `function`; `extern` in class → `method` via existing
  `in_class` scope logic in `_emit_cst` :591), forced
  `has_body=False` regardless of `_cst_has_body`.
- Name/signature/span machinery already handles these shapes:
  `_decl_name_cst` (:250) reads `prototype.name` (function-like
  nodes), `_signature_of` (:141) caps at 120, `_span_text`
  (:132) slices the node span.
- **Deduplication requirement (must test):** an `extern`
  prototype + out-of-class definition (`function int C::ef(...);`
  after `class C { extern function int ef(int x); }`) must yield
  **exactly one** row, body-bearing (verified current slang
  behaviour for the definition side:
  `test_prototype_and_definition_merge`,
  `test_sv_slang_session.py:130` — `C::ef` method, `has_body=True`,
  `start_line==5`, `parent_symbol_id="|C"`). Tree-sitter's own
  behaviour here is arguably *worse* (probe: TS emitted the
  prototype and suppressed the definition as phantom) — slang's
  single-definition row is the target; do not "fix" toward TS.
  Note `_Emitter` key includes `start_line`, so prototype (line
  of declaration) and definition (line of body) have *different*
  keys — body-preference alone will **not** merge them. The fix
  must therefore either (i) merge by qualified name when exactly
  one body-less twin exists (the C++ `merge_header_and_impl`
  unambiguous-pairing rule), or (ii) suppress the body-less twin
  when a body-bearing symbol with the same qualified name exists
  in the package. Owner's rule is the semantic requirement
  ("if there is a body then you merge… just one symbol"); the
  mechanism choice is the implementer's, but it must be pinned by
  the `extern`+definition test expecting one row. C++ also folds
  `decl_coordinates` + declaration's leading comments onto the
  definition (`cpp_adapter.py:564–570` second pass) — SV's
  `ExtractedSymbol` has `decl_coordinates` (models.py) unused by
  the SV paths today; folding is optional polish, matching the
  one-row requirement is not.
- In-class DPI: emit honestly `has_body=False`; ensure the
  flattened-node emission and any prototype-node emission
  collapse to one row (same identity rule).
- DPI export: still no twin (definition row only) — pin it.

Owner disposition for #2: **fix in this change** ("if you can
solve the issue in 20..40 LOC plus tests, please do"). Estimate
stands: ~20–40 LOC in `sv_session.py` + tests, plus the
merge-by-name logic if (i)/(ii) needs more than the existing
emitter — budget accordingly, do not force-fit the estimate.

#### Gap #3 — instantiation edges absent in slang → ADD TO SLANG SESSION

Fixture (verified, 13 shapes probed):

```systemverilog
module leaf; endmodule
module top;
  leaf u_a (), u_b ();
  vendor_ip u_vendor ();
endmodule
```

Tree-sitter: `top` edges `(recv=u_a, callee=leaf, plain)`,
`(u_b, leaf, plain)`, `(u_vendor, vendor_ip, plain)` (unresolved
type kept as spelling). Slang: **no instantiation edges in any
shape** (verified: named, multi-instance, anonymous, parameterized
`#(…)`, with ports, array instance `u_arr [4]`, in `generate`,
nested hierarchy, interface instance, unresolved type,
package-scoped type `p::leaf`, instance-in-class declaration).

Slang *uses* instances (hierarchical calls resolve through them —
`u_leaf.f()` → `leaf::f` in the call-chain probe) but
`_collect_elaborated.cb` returns `VisitAction.Skip` for instances
(`sv_session.py` cb, `k == "Instance"`) and `_attach_calls` only
attaches `CallExpression`s; `_collect_syntax` emits `calls=()`.
Q6's stance ("instances are never emitted") was taken for
*symbols*; edges were never added. This gap **pre-dates** the
removal decision — ama-riscv's `connects` came from call
resolution, not instantiation edges (§8) — removing tree-sitter
only extends the absence to uncovered/admitted files.

**Why it matters under the owner's criterion** (§10.5): unlike
gap #2's DPI prototypes, the instantiation callee (a module /
interface) *is* describable — it has a body and a real summary —
so `top → leaf` edges have genuine summarization value (prompt
dependency lines `- |leaf: <summary>`, topological levels, SCCs).

Tree-sitter's version is spelling-level: `callee='leaf'`,
unresolved; the graph resolves by qualified-name lookup at
summarization time and unresolved types (`vendor_ip` — external)
drop harmlessly. TS quirks found in probe (do not replicate as
goals): anonymous `leaf ();` produced **no** TS edge despite the
docstring's receiver-less fallback (grammar shape differs);
`p::leaf` scoped-type instantiation produced no TS edge.

Owner disposition: **add instantiation edges to the slang session
in this change** — elaborated `InstanceSymbol`s → resolved edges
(`receiver=<instance name>`, callee/`resolved_target`/
`declared_path` = definition qualified name, `kind="plain"`),
attached to the enclosing emitted symbol via the `_attach_calls`
owner machinery; CST walk → spelling-level edges
(`HierarchyInstantiationSyntax` → per-instance edges,
receiver-less for anonymous) so elaboration-empty/broken files
keep the tree-sitter-grade signal. Deduplicate: a symbol must
never carry both the resolved and spelling twin of the same
instantiation. Multi-instance (`u_a (), u_b ()` — one edge per
instance), parameterized, array, `generate`, interface-program
shapes all covered by tests (§10.7). This is the largest of the
two fixes — budget more than gap #2's estimate; it touches
`_collect_elaborated`/`_attach_calls` ownership.

**Probe anomaly to expect in tests:** in the call-chain fixture
slang attached the *resolved call* edge `leaf::f` to `top`
(module) rather than `top::g`, and `top::g` carried nothing —
the `_attach_calls` container-ownership behaviour (§10.4 gap #4
note). Instantiation-edge tests must assert against the actual
owner the implementation chooses (enclosing emitted symbol),
and the choice must be deliberate and commented, not accidental.

#### Gap #4 — dynamic calls (`a.b.c()` chains) → ACCEPT (not a loss)

Fixture (verified, 8 shapes probed):

```systemverilog
module top;
  mid u_mid ();
  function int g();
    return u_mid.u_leaf.f();
  endfunction
endmodule
```

Tree-sitter: `top::g` gets **no call edge** — a
`DynamicCall(receiver_expr="u_mid.u_leaf", method_name="f")`
(`_classify_call` :541: >2 dotted segments → dynamic). Slang:
`top` gets a **resolved plain edge** `leaf::f`
(`recv='leaf'`, `resolved_target='leaf::f'`) — hierarchy resolved
through both instances. Same pattern across the probe: `m.d.method()`
→ `deep::method`; `this.d.m()` → `C::D::m`; `super.new()` →
`Base::new`; `c.get().m()` → **both** `C::get` and `C::m`
resolved (TS saw only `c.get`); `arr[0].m()` → `C::m`. Unresolved
chains (external/broken) produce nothing in slang.
`pkg_scoped_plus_deep` probe: slang emitted *nothing at all*
(`p::D d; d.m(); p::D::static_m();` — no edges) where TS emitted
the attribute edge + a dynamic — record this as a slang
elaboration blind spot in that shape, not a dynamics issue; not
in scope for this change unless it reproduces in the new tests,
in which case surface it, don't silently absorb.

Consumer evidence (§10.5): nothing in `src/` reads
`.dynamic_calls` outside the model definition and the Python
adapter's own emission; graph resolution ignores dynamics by
pinned test (`test_dynamic_calls_never_become_edges`,
`test_graph.py:202`). TS's SV dynamics are write-only annotations.
Under the owner's criterion a `DynamicCall` is exactly an edge
to something undescribable (opaque receiver text, no symbol) —
slang converting them into resolved edges to describable methods
is strictly better. **Owner decision: accept; synthesize nothing.**
Pin with a test: deep chain resolves, `dynamic_calls` empty.

Adjacent recorded quirk (pre-existing, not a removal regression):
slang attributes resolved edges to the *containing module*
(`top`, `mid`) rather than the enclosing subroutine (`top::run`,
`top::g`) — `_attach_calls` ownership. Gap #2's fixture shows the
same (`c_helper` edge on `top`, not `top::caller`). Out of scope
unless the owner reopens it; note in test comments where asserted.

#### Gap #5 — guarded includes / all-branch record → ACCEPT (taken-branch semantics)

Fixture (verified, 3 define-sets probed):

```systemverilog
`ifdef USE_X
`include "x.svh"
`else
`include "y.svh"
`endif
`ifndef SKIP_ME
`include "z.svh"
`endif
`include "plain.svh"
module top; endmodule
```

(with `x.svh`/`y.svh`/`z.svh`/`plain.svh` present in the tree.)

Tree-sitter (defines ignored): includes
`[plain.svh, x.svh, y.svh, z.svh]` (all branches),
`guarded=[x.svh, y.svh, z.svh]`, `import_lines` lists all four.
Slang: no-defines → taken branch `y.svh` (+`z`, `plain`); `USE_X=1`
→ `x.svh` (+`z`, `plain`); `SKIP_ME+USE_X` → `x.svh`, `plain` only.
Resolve events correct in each run (`y/z/plain` resolved,
`diagnosed=False`). `guarded` always empty under slang — the
session builds `ModuleImports` without it (parse_stage session
branch) and slang's preprocessor means untaken-branch includes
never reach the CST.

Two distinct losses, not to be conflated:

1. **All-branch record:** a file included only in an untaken
   branch disappears from the index entirely. Already accepted
   as Q5 single-config behaviour (§8: "includes in untaken
   branches are NOT indexed — documented behaviour change").
   Arguably correct: dead code for this configuration. Risk: a
   package whose filelist defines differ from expectation
   silently loses symbols (documented, accepted).
2. **`guarded` tolerance mechanism:** TS annotates guarded
   spellings so the gate can tolerate a *missing guarded* include
   while a *missing unguarded* one is fatal (historical pins:
   `test_r1_sv_guard_annotation_recorded`
   `test_namespacing_pins.py:386`,
   `test_r1_sv_unguarded_missing_is_fatal` :407 — note HEAD
   `a294d72` "remove never-passing SV guarded-missing pin"
   already deleted the never-passing variant; **re-verify what
   these tests assert today before touching them**, §10.7).
   Under slang the mechanism is *subsumed*: a missing include in
   an untaken branch never reaches the gate (no failure — more
   tolerant, not less); a missing include in a *taken* branch is
   still a diagnosed resolve event through the same fatal path.
   What is lost is diagnostics precision, not correctness.

Fixability trap (why "just annotate" is wrong): reproducing the
all-branch record requires textually scanning the
*unpreprocessed* buffer for `` `include `` in dead branches and
re-injecting records — reintroducing double-counting (taken-branch
file parsed by slang's preprocessor *and* by our text scan;
symbols attributed twice). Annotating only taken-branch records
is trivial but useless: the tolerance value lies entirely in the
dead-branch records we'd have to fabricate.

Consumer evidence: grep confirms **nothing in `src/` branches on
`.guarded`** — model field + serialization only
(`models.py:514–560`), written by the collector, read by no
stage. The deferred gate-tolerance feature is noted in
`test_namespacing_pins.py` comments ("Annotation only — gate
tolerance for guarded includes is deferred").

Owner disposition: **accept** — taken-branch-only is correct
preprocessor semantics; guarded mechanism subsumed.

### 10.5 Consumer evidence behind the dispositions (owner's criterion)

The owner's governing principle, stated during the session and
applied to every gap: *"The whole point of keeping edges is to
keep edges to something we can offer a description for."* Verified
chain in code:

- Summarizer dependency context flows
  `SummarizeStage._item_inputs` (`summarize.py:521`) →
  `_static_dependencies` → `graph.adjacency()` (`graph.py:119`) →
  `_edge_index` → `_resolve_one` per `CallEdge` (`graph.py:158`).
  Edges exist **only between registered symbols**: `_resolve_one`
  returns `None` when the callee qualified name is not in
  `_by_qualified_name`. The prompt dependency block is
  `"- {dep_id}: {summary}"` (`summarize.py:591`) from
  `_current_summary(dep_id)` (:578 — in-run summary, else stored
  summary, else `""` → rendered `"(no summary yet)"`).
  **An edge's only value to the summarizer is the callee's
  summary text.**
- Symbols are summarized from their own source slice
  (`_build_prompt` → `SUMMARY_PROMPT`/`SUMMARY_CLUSTER_PROMPT`,
  source blocks + dep lines; membership/hash machinery
  `_item_inputs`, `_summarize_item`).
- `dynamic_calls`: **no reader in `src/`** (grep: model
  definition `models.py:592–667`, Python adapter emission, SV
  collector emission, session `dynamic_calls=()` literals +
  passthrough :724). Pinned by `test_dynamic_calls_never_become_edges`.
- `.guarded`: **no reader in `src/`** branches on it (grep:
  `models.py:508–560` serialization, collector write at
  `sv_adapter.py:634`). Subsumed per gap #5.
- `module_header`: consumed only by `summarize.py:190,679`
  (module-context prompt block) — cosmetic; slang path sets
  `None` (`parse_stage.py:490,756`). Reproducible from CST if
  ever wanted; out of scope here.
- `has_body`: consumed by C++ pairing (`merge_header_and_impl`),
  clang cache preference, and model validation
  (`models.py:652` — `has_body=False` only for method/function).
  No summarize-stage branch on `has_body` (grep: none in
  `indexer/`).

Application of the criterion, gap by gap (this is the reasoning
the owner signed off on — do not re-litigate without new
evidence):

- **#4 dynamics:** undescribable by construction (opaque
  receiver) + unread ⇒ not a loss; slang's resolved edges win.
- **#5 guarded:** annotation unread; dead-branch symmetry handled
  by preprocessor semantics ⇒ not a loss.
- **#2 prototypes:** the owner's challenge — *"if we do not know
  anything of c_helper()… how does preserving it help the LLM
  summarize what caller() does?"* — is **correct for DPI imports
  specifically**: a DPI prototype's summary (generated from its
  one-line declaration slice) is near-vacuous ("DPI-C imported
  function taking an int"), and under the criterion alone the
  row earns ~nothing for summarization. The owner then generalised
  and resolved it via the C++ precedent (gap #2): body-less
  declarations are kept as symbols *because they still need a
  summary* and pairing rules govern duplicates — the C++ model
  does not distinguish "declaration of a C body" from
  "declaration of an SV body elsewhere"; it distinguishes
  **paired** (merge) from **unpaired** (keep). Owner's final
  instruction: fix it in the slang pass (cheap), general point
  noted for the design record. Record both halves honestly in
  the implementation PR description/commit body: criterion says
  DPI rows are low-value for summarization; C++ parity + the
  pairing rule say emit-and-merge-xs. Search/fetch
  discoverability (`search_library("c_helper")`, declaration
  fetch) is the secondary, real benefit for unpaired rows.
- **#3 instantiations:** callee describable (module body +
  summary) ⇒ edges pass the criterion outright ⇒ fix justified
  on summarization value alone, before parity.
- **#1 typedef:** neither parser can be blamed into a fix within
  scope; slang 12.2 limitation, documented ⇒ accept.

### 10.6 Implementation plan (concrete steps, in order)

Preconditions: work on `main` from HEAD `c7ec145` (+ this doc's
commit). python 3.11+, `pip install -e '.[index]'` present
(pyslang importable — verify before debugging any slang-shape
surprise; tree-sitter-shaped SV results = pyslang missing in
worker child).

**Step 0 — baseline.** Run full suite + `ruff check src tests` on
the untouched tree; record counts (expect ≈966 passed / 52
skipped per §9 — investigate any delta *before* changing code).
Confirm `pyslang` + `tree_sitter_systemverilog` both import.

**Step 1 — `sv_session.py` gap #2 (prototypes).**
- Probe exact CST shapes first (scratch, public dumps OK):
  `DPIImportSyntax` (module — confirmed `[span]` node inside
  module; also package/class/CU), `ClassMethodPrototypeSyntax`
  (`extern` — confirmed name), DPI `context`/`pure` variants,
  task-form DPI imports. Record attribute paths
  (`prototype.name` etc.) before coding the emission branch.
- Extend `_collect_syntax` emission: map the two node types to
  subroutine emission with forced `has_body=False`; kind:
  DPI import function/task → `function` (task→`function` per
  `_CST_KINDS` convention), `extern` in class → `method` with
  `parent_symbol_id` via existing `in_class` logic. Scope via
  `_cst_scope_parts` as for other CST declarations.
- Implement the pairing rule (owner's, §10.4 gap #2): exactly one
  row per identity. If a body-bearing symbol with the same
  qualified name exists in the package, the body-less prototype
  must not survive as a second row (choose mechanism (i)
  merge-by-name-unambiguous or (ii) suppress-body-less-twin;
  `_Emitter` key includes `start_line` so existing
  body-preference does **not** cover prototype-vs-definition at
  different lines — verify with the `extern`+definition fixture
  in both emission orders). Optionally fold
  `decl_coordinates` (+ declaration comments when definition has
  none) per C++ second pass — nice-to-have, one-row is the
  requirement.
- In-class DPI: exactly one row, `has_body=False`.
- DPI export: no row beyond the definition (pin).

**Step 2 — `sv_session.py` gap #3 (instantiation edges).**
- Elaborated: stop discarding instances wholesale — capture
  `InstanceSymbol`s during `_collect_elaborated`; for each,
  resolve definition qualified name (same helpers as
  `_target_qualified` :84 / `_target_declared_file` :101);
  emit `CallEdge(receiver=<instance name>, callee_name=<leaf>,
  call_kind="plain", resolved_target=<def qualified>,
  declared_path=<def qualified>)` attached to the enclosing
  emitted symbol. Owner = nearest enclosing emitted symbol of
  the instantiation's file/span (reuse `_attach_calls.owner_for`
  :652 semantics; state the ownership choice in a comment —
  module/container ownership matches current call-edge behaviour
  and TS's module-attached instantiation edges).
- Multi-instance `leaf u_a (), u_b ();` ⇒ one edge per instance,
  receivers `u_a`, `u_b` (TS shape, now resolved).
- Syntax walk (`_collect_syntax`/`_emit_cst` path): spelling-level
  instantiation edges from `HierarchyInstantiationSyntax`
  (probe exact class name/attributes first — TS grammar name is
  `module_instantiation`/`hierarchical_instance`, slang CST
  differs), receiver-less edge for anonymous form. These exist
  **only** so elaboration-empty files keep signal; dedupe against
  elaborated edges by (owner identity, receiver, callee) so no
  symbol carries twin edges for one instantiation.
- Unresolved/external types (`vendor_ip`): elaborated path —
  slang elaborates unknown modules under `IgnoreUnknownModules`;
  decide emission by probe (emit spelling edge with stub target
  or drop — graph drops unresolved harmlessly either way;
  document choice in code comment + test).
- `generate` blocks, parameterized `#(…)`, array instances,
  interface/program instantiations: covered shapes; probe each
  before asserting (visitor reaches generate-nested instances?).

**Step 3 — `parse_stage.py` routing (the only production-code
behaviour change besides step 1–2).**
- `_walk_and_parse` (:761–762): for `slang`-backend adapters
  (`_session_backend_of(adapter_cls) == "slang"` — guard on this
  specifically so C++ cascade and Python structural paths are
  untouched), do **not** call `extract_file`. Files with no
  session symbols get an empty-but-stored `ParseResult` built
  from the session outcome shape (`backend="slang-session"`,
  `ModuleImports` via `adapter_cls.session_import_groups(raws)`
  from `session.imports_by_file`, `module_header=None` — mirroring
  the existing session branch at :753–757): file text/filestamp
  still stored, recorded zero-symbol, parse failures still
  recorded never raised (:769 area semantics preserved).
- `_parse_admitted` (:631): for slang-backend adapters, dispatch
  a single-file slang session through the worker:
  `ParseRequest(package_root=<real workspace root>,
  files=(rel,), backend="slang", defines=<adapter
  declared_defines>, sv_include_dirs=<declared incdirs>)` via the
  same `_run_parse`/pool path `_rescue_parse` uses (:446);
  filter outcome symbols to `relative_path == rel`; build
  `ParseResult` from outcome (`backend="slang-session"`,
  imports via `session_import_groups`). Rare path ⇒ per-file
  child runs acceptable. Failure handling: mirror `_rescue_parse`
  degrade-to-empty (log + empty result) — admitted-file parse
  must never kill the run (current contract at :631 try/except).
  **Do not touch the C++ rescue hook wiring** (`adapters()` :225
  passes `rescue_fn=self._rescue_parse` to session-backed
  adapters; `CppAdapter` consumes it, SV ignores it — leave).
- Rewrite SV-describing comments in `parse_stage.py` ("ladder",
  "everything else goes through its adapter" :725 docstring) to
  state the slang-only routing. C++ ladder comments stay.

**Step 4 — `sv_adapter.py` strip tree-sitter.**
- Delete: `sv_collector` import (:54), `normalized_serialization`
  fork (:563), `extract_file` body (:591) → replace with explicit
  raise: *"SV extraction runs in the slang session; dispatch via
  worker backend='slang'"* (loud failure if any generic path ever
  calls it — owner preference over silently inheriting the base
  stub; base class `LanguageAdapter.extract_file` is not meant to
  be inherited silently — check `base.py:224` raise contract
  before choosing override-vs-inherit, keep the loud failure
  either way), `_comment_index` (:641), `_Language`/`_LANGUAGE`
  (:657–672).
- Add `resolve_backend` override returning `"slang-session"`
  (base default returns `"tree_sitter"` `base.py:507`; C++
  overrides at `cpp_adapter.py:199`) so no SV path reports
  tree_sitter. Check `parse_stage`/stats consumers of
  `result.backend` strings before finalizing the label
  (`"slang-session"` matches `_BACKEND_LABEL` `sv_session.py:34`
  and the existing session branch).
- Rewrite module docstring: slang-session extraction, import
  grammar ownership, no per-file structural extraction.
- Remove now-unused imports (expect: `ModuleHeader` usage,
  `tree_sitter`-only helpers) — let Ruff find them; **no**
  silencing annotations.
- Keep (untouched, §10.1 list): `session_import_groups`,
  `is_builtin_import`, `import_roots`, `detect_import_roots`,
  `local_module_names` + `_declared_names_in`,
  `include_candidates`, `declared_source_files`,
  `declared_defines`, `declared_include_dirs`,
  `interpretation`, class attrs.

**Step 5 — delete `sv_collector.py`; `pyproject.toml`; `__init__`.**
- `delete_file src/ai_librarian/parsing/sv/sv_collector.py`
  (only consumer was `sv_adapter.py`).
- `pyproject.toml`: remove `"tree-sitter-systemverilog>=0.5",`
  (:27) from core deps. Leave `tree-sitter`, `tree-sitter-python`,
  `tree-sitter-cpp`, `pyslang>=12` (index extra) untouched.
- `parsing/sv/__init__.py`: rewrite docstring (slang session only;
  pyslang child-only import rule retained).

**Step 6 — docs sweep (minimal, false statements only).**
- This file: fix §9's stale runbook line ("without it
  `parse_stage` falls back to the structural ladder") → hard-fail
  reality; §10.9 add the removal record when implemented
  (one short subsection: what was deleted, steps 1–5 summary,
  test-count delta). Leave §§1–8 historical text; §1 blockquote
  gains a pointer to §10 (it says "remains only as fallback" —
  now false; add erratum line, don't rewrite baseline).
- Docstrings per steps 3–5.
- **Out of scope (already-tracked follow-up, §9):** README /
  `scripts/e2e3/` ground-truth re-curation (ama-riscv baseline
  numbers describe tree-sitter), `fetch_fixtures.py` comments.
  Grep-proof step (§10.8) covers `src/`; e2e3 text drift is
  pre-existing and explicitly deferred.

**Step 7 — `DECLARED_FILE_ATTRIBUTION`**: deliberately unchanged
(`False` inherited). Flipping to `True` (C++ precedent,
`gate_stage.py:357` consumption exists) is a separate change with
its own pins. Do not bundle.

### 10.7 Test plan (public interfaces only)

Policy: no poking `_`-prefixed internals (existing suites already
comply — `test_sv_slang_session.py` goes through `worker.serve`;
`test_parsing_systemverilog.py` through public hooks). New slang
tests go in `test_sv_slang_session.py` via `_serve`/`_by_name`
helpers (:39–47); pipeline-level pins in
`test_namespacing_pins.py` / scope tests via `_run`.

**`tests/python/test_parsing_systemverilog.py` (402 lines,
`extract_file`-built via `rootless_adapter` :19,28):**
- DELETE extraction/classification/hash tests that only exercised
  tree-sitter: symbol extraction suites (`test_extracts_*`,
  kind-mapping, scoping, signature, phantom, DPI-prototype TS
  test at :330ish `test_dpi_import_declares_bodyless_symbol…`,
  instantiation-edges TS test :168, dynamic/classification tests,
  normalized-hash invariants, `test_empty_source_raises_parse_error`).
  Port still-valuable cases (kind mapping incl.
  program/checker/config→class, non-ANSI header, 120-char sig
  cap, typedef-not-phantom) to `test_sv_slang_session.py` via
  `serve` where not already covered — several already are
  (typedef :116, prototype-merge :130, macro :50, includes :67,
  calls :78, defines :103, broken-syntax :147, hash :155,
  comments :168, include-records :185, isolation :196).
- KEEP + RETARGET: registry routing (`get_adapter`/`adapter_for_language`
  :37–38), session-backend declaration (:41–47 — update:
  `resolve_backend == "slang-session"`, drop `backend ==
  "tree_sitter"` assertion), import roots/builtins/groups
  (`import_roots`, `is_builtin_import`, `session_import_groups`),
  `interpretation` (:231–238), `search_query`/`search_api_query`
  (:225), filelist/defines/scope hooks, `local_module_names`
  (regex — survives verbatim), `resolve_file_relative` pins.
- The file must remain green with `extract_file` raising: any
  surviving test that calls `extract_file` on SV is a bug in the
  test port, not a reason to keep the method.

**`tests/python/test_sv_slang_session.py` — ADD:**
- Gap #2: DPI import function+task in module/package/class/CU
  (`has_body is False`, kind, signature); `context`/`pure`
  variants; lone `extern` method (`has_body is False`,
  `parent_symbol_id`); `extern`+definition ⇒ exactly one
  `C::ef` row, `has_body is True` (extend existing :130 test —
  do not duplicate); in-class DPI ⇒ one row `has_body is False`;
  DPI export ⇒ no twin row; cross-scope `p::c_helper` caller
  still resolves edge.
- Gap #3: named/multi-instance (`u_a`,`u_b`)/parameterized/
  array/`generate`/interface instantiations ⇒ resolved edges on
  the owner with correct receiver+`resolved_target`; unresolved
  type (`vendor_ip`) ⇒ per chosen emission rule (§10.6 step 2);
  elaboration-empty broken file ⇒ spelling instantiation edges
  from CST walk; no symbol carries duplicate twins.
- Gap #4 pin: `u_mid.u_leaf.f()` deep chain ⇒ resolved edge,
  `all(s.dynamic_calls == () for s in symbols)`.
- Gap #1: extend :116 comment to cite accepted limitation;
  assert `cb_t` never emitted across placements (in-module /
  in-package / CU typedef-first) — do not assert the swallow as
  desired.

**`tests/python/test_namespacing_pins.py`:**
- SV `extract_file` uses at :398–404
  (`test_r1_sv_guard_annotation_recorded` :386 — asserts
  `"missing_tb.svh" in result.module_imports.guarded`): TS-only
  mechanism, **rewrite at pipeline level** — guarded-missing
  include in untaken branch ⇒ run succeeds, no verdict failure;
  taken-branch missing include ⇒ fatal (the :407
  unguarded-missing pin's scenario survives via resolve events).
  Delete the direct `extract_file` guarded assertion.
  **Verification point (flag to owner if it fails):** confirm
  L3 (`test_l3_sv_package_import_and_builtins`) / R1 / R2 / R3
  pipeline tests still pass under slang unchanged; a *taken-branch
  guarded-missing* include turning fatal (previously tolerated
  via annotation) is a behaviour change — surface it in the diff
  review, do not silently absorb or "fix" the gate.
- `local_module_names` SV use (:125) and `SvAdapter` root pins
  (:193, :202 empty-tree) — survive untouched (regex path).

**Pipeline/scope tests** (`test_scope_manifest.py:133`
filelist-scope, indexer pipeline SV cases): expected unchanged;
any expectation delta called out individually in diff review.

**Scratch probes as acceptance fixtures:** re-run
`.chatty/scratch/gap{1..5}_*.py` equivalents post-change —
expect: #2 fixed (rows present, merged), #3 fixed (edges),
#1/#4/#5 as accepted. (Probes use public interfaces; recreate
from §10.4 fixtures if scratch was cleared.)

### 10.8 Verification sequence (before showing diff)

0. Baseline (step 0 above) recorded.
1. `pytest` full suite — delta vs baseline explained line-by-line
   (deleted TS tests, ported pins, new slang tests).
2. `ruff check src tests` clean (no new ignores/annotations).
3. `format_file` (yapf, `.style.yapf`, 2-space) on every touched
   `.py` file.
4. Grep-proof: zero hits under `src/` for
   `tree_sitter_systemverilog`, `sv_collector`, `_Collector`,
   `_COMMENT_NODES` (except this doc's historical text);
   `extract_file` SV call sites gone from `parse_stage.py`.
5. Gap probes re-run (§10.7).
6. ama-riscv e2e **only if** fixtures present
   (`scripts/e2e3` — not in git; re-clone if absent, else skip
   and say so).
7. Show full diff hunk-by-hunk with per-hunk rationale (project
   process). **Commit only on owner approval.** No amend/squash.
   Expected churn statement for the diff review: one-time reindex
   for previously tree-sitter-parsed files only
   (uncovered/admitted); session-covered SV hashes unchanged
   (CST `NoTrivia` both sides); C++/Python hashes untouched by
   construction.

### 10.9 Explicitly out of scope / follow-ups (do not do in this change)

- `DECLARED_FILE_ATTRIBUTION=True` for SV (separate change).
- Typedef-callback workaround (gap #1 options b/c).
- `module_header` reconstruction for slang path (cosmetic;
  `summarize.py` prompt block only).
- DynamicCall synthesis (gap #4 — no consumer).
- Guarded/all-branch include fabrication (gap #5 — trap, §10.4).
- README / e2e3 ground-truth re-curation (§9 follow-up).
- C++ cascade changes of any kind.
- `_attach_calls` container-ownership quirk (recorded §10.4 #4;
  revisit only if owner reopens).
- `pkg_scoped_plus_deep` slang blind spot (§10.4 #4 probe) —
  surface only if reproduced by new tests.

### 10.10 One-paragraph resume brief (for a cold session)

HEAD is `c7ec145` on `main`: slang session is primary for SV,
tree-sitter survives only in `sv_collector.py` + `SvAdapter.extract_file`
called from exactly two `parse_stage.py` sites (`_walk_and_parse`
else-branch for session-empty files, `_parse_admitted` for
reachability-admitted files). Owner-approved plan (§10.6): fix
prototypes + instantiation edges inside `sv_session.py`, route
both ladder sites through slang (empty-result for session-empty
files; single-file worker dispatch for admitted files), delete
`extract_file`/collector/`tree-sitter-systemverilog` dep, retarget
tests to `worker.serve` — with gaps #1/#4/#5 accepted as
documented. Start at §10.8 step 0, implement §10.6 steps 1–6,
verify §10.8, show diff, commit on approval only.
