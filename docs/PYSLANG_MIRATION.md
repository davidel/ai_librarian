# pyslang migration status

Status record for the migration of SystemVerilog parsing from the
tree-sitter structural adapter to pyslang (the Python bindings for slang).
Written before implementation began, per project process: analysis and
verified findings first, plan approval second, code last.

Option **B** (full slang `Compilation` session) is chosen and
implemented in the working tree (pending review diff + commit approval)
— see §9. §§1–7 below preserve the pre-migration baseline and the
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
