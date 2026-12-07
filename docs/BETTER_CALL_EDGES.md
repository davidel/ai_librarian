# Better Call Edges: C++ Attribution (libclang Primary, tree-sitter Dig Fallback)

## Status

Proposal, reviewed against the code (2025 review pass — see "Verified
findings" below). Agreed direction with the maintainer:

> If libclang is available, we should just use that, as it is much more
> powerful than tree-sitter. But if libclang is not available, the
> tree-sitter fallback should "suck less" and be able to find missing
> links — by digging into the source/includes to find proper links.

**This change-set**: this document only.
**Next change-set(s)**: the implementation, tier by tier (see
"Implementation order").

This is the precursor to `WEBSEARCH_PER_API_GLOBAL_CACHE.md`: its
Decision table routes all C++ roots to the zero-API fallback lane
"until the C++ attribution work lands". This document is that work.

## Motivation

Today every C++ package produces roots with **zero APIs**:

1. The adapters emit **no import bindings** for C++ (only
   `cpp_system` / `cpp_local` include lists).
2. Namespace-qualified calls keep their qualification *inside* the
   callee spelling (`ns::fn`, `call_kind="namespace"`), which
   `qualified_api` splits on `::` and maps to a root spelled `ns` —
   but no binding ever exists, so the file is skipped before any of
   that can be attributed.
3. `aggregate_usage` therefore records nothing for C++ files
   (absence is the signal), and the import gate classifies the
   include roots as zero-API → the per-API websearch design can
   never fire its per-API loop for C++.

The websearch proposal compensates with a fallback lane (root-level
excerpt, no LLM summary). That is a floor, not a fix: C++ packages —
arguably the ones with the richest external-library surface — get the
worst documentation.

**Why this is a wiring problem, not a parser problem.** The repository
has two C++ backends, and both funnel into the same attribution join:

| Backend | Engine | Emits |
|---|---|---|
| `parsing/cpp_adapter.py` | tree-sitter | `CallEdge` evidence records by *text shape* |
| `parsing/clang_session.py` (via `clang_ng_backend.py`) | libclang | `CallEdge` evidence records by *spelling* |

Both keep the same downstream contract — *"resolution and package
filtering happen in the graph stage"* — so the join in `usage.py`
receives equally degraded evidence from either. The difference is that
**libclang has the resolution and throws it away**.

## Verified findings (against the code)

1. **Both backends emit the same degraded evidence shape.**
   `cpp_adapter._collect_calls` builds `CallEdge`s from tree-sitter
   nodes; `clang_ng_backend.collect_calls` walks clang's `CALL_EXPR`
   family. Both reduce every call to `(receiver, callee_name,
   call_kind)` before the graph stage sees it.

2. **libclang discards full declaration resolution.** For every
   non-dependent call, the clang AST has `cursor.referenced` — the
   declaration cursor, carrying its qualified namespace chain
   (`Eigen::Matrix`) and its defining translation unit
   (`/usr/include/eigen3/Eigen/Dense`). `collect_calls` emits only the
   *referenced declaration's spelling* as `callee_name` and falls back
   to the expression spelling when `referenced is None` (dependent
   templates). The declaration identity is dropped at the source.

3. **The spelling/qualification mismatch is a property of the join.**
   `qualified_api`'s namespace branch splits the `ns::fn` spelling and
   takes the first component as the import root. `Eigen::Matrix`
   therefore attributes to root `Eigen`, while the include root is
   `eigen3` — the *declared-in file* would have attributed correctly.

4. **Include resolution already exists in both backends.** The
   tree-sitter adapter resolves bracket includes to real paths at
   every depth (case 2, `ClangBackend.system_include_dirs()`), and
   quoted includes to package files. The clang session scans the
   written directive lines and pairs them with the resolution stream
   — deliberately keeping the *written* spelling (`<cstdio>`, not
   `stdio.h`) because the import gate requires it, while the resolved
   target path is available alongside.

5. **The missing piece on the tree-sitter side is header *contents*.**
   Include resolution yields concrete file paths; nothing ever opens
   those files. The link `path → declared names`
   (`/usr/include/eigen3/Eigen/Dense` declares `namespace Eigen`) does
   not exist anywhere in the pipeline.

6. **`CallEdge` already carries an optional `resolved_target` field**
   (evidence-record contract, populated only by other paths). Whether
   tier 1 fills it with the declared path or emits a sibling evidence
   record is an implementation decision (Open question 1).

7. **Zero-API roots are absent, not empty.** `aggregate_usage` skips
   files without bindings — C++ roots don't appear as empty records,
   so enabling attribution changes nothing about record shape, only
   about which roots exist and what they contain.

8. **Attribution today is *correct but incomplete* for Python** (post
   hygiene fix), and the per-API design builds on exactly that
   surface. The C++ work extends the same surface to a second
   language; it does not change the Python contract.

## Direction (agreed with the maintainer)

Attribution is **tiered by parser capability**:

- **Tier 1 — libclang available: use it fully.** Per-call declaration
  resolution: emit the callee's *declared* qualified path and defining
  file when `cursor.referenced` exists. Attribution happens by *where
  the callee is declared*, not by how the call is spelled. Spelling
  remains only the fallback for dependent calls.
- **Tier 2 — no libclang: the tree-sitter fallback digs.** The
  adapter opens the already-resolved include targets, parses them
  with the same tree-sitter grammar, and mines top-level declarations
  to build the missing links (synthetic bindings + using-directive
  qualification). Best-effort by nature, honestly degraded.

Both tiers share one piece of new infrastructure: a **reverse include
index** (resolved header path → import root). Tier 1 needs it to map
a defining file to a root; tier 2 needs the same closure to know
which files to dig and which root each mined name belongs to.

## House conventions (binding for all change-sets of this work)

- **No references to `docs/*` inside code** — no comments or
  docstrings pointing at this document or any other. Designs live in
  the doc; code refers to symbols and modules only.
- **No Python typing annotations** — no parameter or return
  annotations anywhere (including tests). Shapes are documented in
  docstring prose (``dict[str, str]: ...`` style), matching the
  existing house style. Wire records stay plain namedtuples with
  ``__defaults__``.
- Formatting/tooling: yapf via `.style.yapf` (2-space indent, Google
  style), clang-format for C/C++, ruff clean with no suppression
  comments. Tests exercise public interfaces only — never
  underscore-prefixed internals. No "Co-Authored-By:" lines in
  commit messages.

## Design

### 1. Tier 1 — clang session emits declaration-resolved attribution

Extend `collect_calls` (clang session): when `cursor.referenced` is
not None, also emit

- the declaration's **qualified path** (`Eigen::Matrix`,
  `boost::asio::io_context`), built from the cursor's semantic-parent
  chain, and
- the declaration's **defining file** (`cursor.location.file`,
  realpath'd, package-root-relative — the same normalization the
  symbol extraction already applies).

Attribution contract (graph stage): a call edge with declaration
evidence attributes to the import root that owns the defining file,
via the **reverse include index** (§2). The spelling branch becomes
the fallback and only fires when the declaration is unknown
(dependent templates) or the defining file is outside every known
root.

What this fixes immediately:

- `Eigen::Matrix` on `#include <eigen3/Eigen/Dense>` attributes to
  root `eigen3` with API `Eigen.Matrix` — no spelling heuristic.
- Unqualified calls inside `namespace foo` (`bar()` resolving to
  `foo::bar`) attribute to the declaration's real home.
- Package-internal calls (declaration inside the package's own tree,
  reached via quoted includes) are identified as internal and
  **dropped from the usage surface** (§5) instead of surfacing as
  external websearch roots.

### 2. Reverse include index (shared infrastructure)

A process-wide map: **resolved header path → import root**, built
from each backend's include-resolution records:

- tree-sitter adapter: the case-2/case-3 resolved targets and quoted
  package files it already classifies.
- clang session: the resolution stream it pairs with the written
  directive lines.

Closure rule: an import root owns its direct includes **and their
transitive includes** (`Dense` → `Core` may hold the namespace).
Cache key: `(realpath, size, mtime)` — system headers are global, so
one index amortizes across every package. Package-owning headers are
excluded (they are *internal*, not roots).

Tier 1 consults it for `location.file`; tier 2 consults it for which
files to dig and which root each mined declaration belongs to.

### 3. Tier 2 — the tree-sitter header dig

When libclang is unavailable, `cpp_adapter` digs into the resolved
include targets:

1. **Open the header, parse with the same tree-sitter grammar**
   (cheap: same parser, new input).
2. **Mine top-level declarations**:
   - `namespace X { ... }` → names under root of the header
   - top-level `class` / `struct` / function declarations
   - `using A = B;` (alias surface)
   - `using namespace X;` / `using X::y;` — already collected as raw
     `using_directives` text — used to qualify *unqualified* plain
     calls inside the includer.
3. **Build synthetic bindings**: `Eigen=eigen3`, shaped exactly like
   `ModuleImports.bindings` (`name=dotted.path`). The existing join
   (`qualified_api`, `aggregate_usage`) consumes them **unchanged** —
   the adapter's binding-less-file skipping flips to
   binding-full for C++ with zero join changes.
4. **Confidence ordering**: direct include of the header declaring
   the name wins; transitive closure only when no direct header
   claims the name. Mined links are *hints* — they never override
   tier-1 declaration evidence (they can't: different backends).
5. **Cache** mined declarations process-wide by
   `(realpath, size, mtime)`; system headers amortize.

Honest limits of the dig (documented, not hidden): forward
declarations in unrelated headers can drag a namespace into a
closure it doesn't own (mitigated by the direct-first rule); macro
machinery is invisible; templates resolve by spelling only.

### 4. What the attribution contract gains per tier

| Evidence | Tier 1 (libclang) | Tier 2 (dig) |
|---|---|---|
| Qualified API name | declaration's real path (`Eigen.Matrix`) | mined `namespace X` + spelling join (`Eigen.Matrix`) |
| Root | defining file → reverse index (`eigen3`) | declaring header's root via mined bindings (`eigen3`) |
| Internal vs external | declaration inside package tree → internal | declaration in package-quoted header → internal |
| Unqualified calls | resolved by semantic parent (`foo::bar`) | via `using_directives` qualification only |
| Dependent templates | spelling fallback | spelling (all it has) |
| Macro-generated calls | expansion-site spelling | invisible |

### 5. New filtering rule: internal calls leave the usage surface

Today C++ produces *zero* attribution, so nothing is filtered. Once
attribution works, calls whose declaration lives in the package's
own tree (quoted include targets, package files) must be **dropped
from the usage surface** as non-external. Deliberate behavior
change; the win is that package-internal churn stops polluting
websearch. The import gate's INTERNAL/EXTERNAL classification is the
authority; attribution merely feeds it its first real C++ evidence.

### 6. Interplay with `WEBSEARCH_PER_API_GLOBAL_CACHE.md`

- C++ roots stop being zero-API → they flow into the **per-API
  lane**: `cpp:{root}` lane keys (unchanged key semantics, §9 of that
  doc) now carry real `apis` lists and fire targeted searches.
- The zero-API fallback lane shrinks to *genuinely unresolvable*
  roots (no mined names, no resolution) — it must be kept, not
  deleted: a C++ root whose headers can't be mined still deserves
  the root-level excerpt.
- `test_cpp_unresolvable_lane_searches_cpp_language` (that doc's
  test 6) stays green via the fallback lane.
- Sequencing: this work lands **after** the websearch pipeline
  change-set, as its own change-set(s), so the lane upgrade is a
  deliberate, observable step.

### 7. What stays unattributable (inherent, both tiers)

- Macro-generated calls: attribute by expansion-site spelling (the
  preprocessor has already substituted; the AST sees expansion text).
- Dependent templates: `referenced is None` until instantiation —
  spelling fallback stays (tier 1), pure spelling (tier 2).
- Virtual calls resolve to the static type's declaration (tier 1);
  the dig sees only spellings.
- Anything the preprocessor hides entirely (token pasting, etc.).

These are documented degradation, not bugs: the websearch lane's
invariant ("the lane never fails a run") already absorbs unknowns.

### 8. Degradation matrix

| Failure | Handling |
|---|---|
| libclang unavailable | Tier 2 dig; attribution quality degrades, contract unchanged |
| Header unresolvable (no system dir match) | Root stays zero-API → websearch fallback lane |
| Header resolves but parses to nothing minable | Root stays zero-API → fallback lane |
| Mined name collides across roots | Direct-include header wins; tie → none (degrade to unknown) |
| `referenced` is None (tier 1) | Spelling fallback, current behavior |
| Defining file outside all known roots | Dropped from usage surface (not external, not internal-package) |

### 9. Tests (new / changed)

New (`tests/python/`, fixture packages under the existing harness):

1. **Tier 1 declaration attribution** — clang-session fixture: call
   `Eigen::Matrix` with `<eigen3/Eigen/Dense>` ⇒ root `eigen3`,
   API `Eigen.Matrix` (not root `Eigen`).
2. **Tier 1 internal-call dropping** — quoted include of a package
   header, call into it ⇒ absent from usage surface.
3. **Tier 1 dependent-template fallback** — `referenced is None` ⇒
   spelling evidence, same as today.
4. **Reverse include index transitivity** — namespace declared one
   hop down the include chain attributes to the importing root.
5. **Tier 2 synthetic bindings** — no libclang, header mining yields
   `Eigen=eigen3` ⇒ same attribution as tier 1 for that case.
6. **Tier 2 using-directive qualification** — `using namespace ns;`
   + bare `fn()` ⇒ `ns.fn` under the mined root.
7. **Tier 2 direct-beats-transitive** — name claimed by a direct
   header and a transitive one ⇒ direct wins.
8. **Cache** — second package with the same system headers ⇒ no
   re-dig (cache hit on `(path, size, mtime)`).
9. **Zero-API fallback preserved** — unminable root still gets the
   root-level excerpt lane (websearch doc test 6 stays green).
10. **Stats** — additive counters (e.g. `cpp_attributed_calls`,
    `cpp_dropped_internal_calls`) don't break existing stats tests.

Changed: tests asserting C++ roots are always zero-API, if any.

### 10. E2E verification (`scripts/`)

The unit suite does not see real corpora; two rigs under `scripts/`
do. Attribution changes parse behavior, so every implementation
change-set must clear them per the e2e3 README's
"Regenerating baselines" process:

- **`scripts/e2e3/run_offline.py --fixture <name>`** — offline, no
  LLM/network: the real `IndexPipeline` over a fixture scored against
  `ground_truth/<name>.yaml` (`usage_surface` scored as an apis-subset
  with exact `call_sites`). **Setup**: only `demo-bazel` is tracked
  in-repo (`scripts/e2e3/fixtures/`, drift-checked by content SHA);
  the C++ corpora are fetched — `scripts/e2e3/fetch_fixtures.py`
  shallow-clones them at pinned SHAs, and re-runs verify the cache
  has not drifted. Affected fixtures today: `fmt`, `nlohmann-json`,
  `pybind11`, `abseil-cpp`, `benchmark` (the Python set — `attrs`,
  `requests`, `httpx`, `pydantic`, `sqlalchemy` — is
  contract-unaffected per finding 8, but re-run one as a canary).
  Tier 1 changes clang call evidence; tier 2 changes structural-call
  attribution. The C++ ground truths currently pin store minima and
  anchor edges, not `usage_surface`; internal-call dropping (§5)
  feeds `aggregate_usage` only, so store-level graph edges are
  untouched.
- **`scripts/e2e3/check_cpp_fixes.py --scenario all`** — `blocked`
  runs a fake-`clang` subprocess, i.e. it pins **tier 2 on the real
  fmt corpus** (9/9 today); `cascade` pins tier 1 (9/9 today). If a
  tier legitimately changes a pinned assertion, re-curate and re-bless
  deliberately — never silently.
- **`scripts/e2e2/`** — the live-fire rig (real CLI, real endpoints)
  gates on `score_queries.py --lang cpp` (golden 15/15 at top-10 on
  `demo_repo_cpp`). Manual by design; run it as the acceptance gate
  when a tier lands: recall must not regress, and the usage surface
  the summaries see should only improve.

Determinism requirement inherited from the e2e3 rigs: cold and warm
runs must produce bit-identical `dep_tree_hash`. The reverse include
index (§2) and the mined-declaration cache (§3) therefore need the
same replay discipline as the clang-session AST cache — persisted
keyed by `(realpath, size, mtime)`, replayed on warm runs, never
re-derived from re-opened inputs.

## Files to touch (implementation change-sets)

1. `docs/BETTER_CALL_EDGES.md` — this document (**this change-set**)
2. `src/ai_librarian/parsing/clang_session.py` — tier 1: `referenced`
   declaration path + defining file in call evidence
3. `src/ai_librarian/parsing/clang_ng_backend.py` — tier 1: wire the
   extended evidence through the proto boundary
4. `src/ai_librarian/parsing/proto.py` — extended call evidence
   fields (if not fitting `CallEdge.resolved_target`)
5. `src/ai_librarian/parsing/cpp_adapter.py` — tier 2: header dig,
   synthetic bindings, `using_directives` qualification
6. **new** `src/ai_librarian/indexer/include_index.py` (or
   `parsing/`) — reverse include index, shared by both tiers
7. `src/ai_librarian/indexer/usage.py` — internal-call dropping,
   declaration-evidence branch in `qualified_api`
8. `tests/python/test_cpp_*.py`, `tests/python/test_indexer_pipeline.py`
   — tests above

## Files to NOT touch

- `parsing/python_adapter.py`, `parsing/base.py` — Python attribution
  contract unchanged (finding 8).
- Import gate classification (`_resolve`, `classify`) — the gate is
  the INTERNAL/EXTERNAL authority; it receives better evidence, its
  rules don't move.
- `WEBSEARCH_PER_API_GLOBAL_CACHE.md` decisions — none are reopened;
  its fallback lane *shrinks*, it doesn't change shape.

## Implementation order

1. **This change-set** — this document only.
2. **Tier 1 change-set** — clang session declaration evidence +
   reverse include index + `usage.py` internal-call dropping + tests
   (independently green, independently committable).
3. **Tier 2 change-set** — tree-sitter dig + synthetic bindings +
   using-directive qualification + tests.

## Open questions

1. **Evidence shape for tier 1** — fill `CallEdge.resolved_target`
   (already on the record) vs. a dedicated `declared_path` +
   `declared_file` pair. Filling `resolved_target` reuses the
   existing field; a dedicated pair preserves the receiver/callee
   spelling alongside the declaration for debugging. Decide at
   implementation time.
2. **Dig depth default** — direct includes only (cheaper, may miss
   namespaces one hop down) vs. full transitive closure (cached,
   catches nested declarations). The reverse index is transitive by
   construction (§2); the *mining* depth (tier 2) is the open half.
3. **Per-API symbol attribution for C++** — the websearch doc's §7
   `symbols` field needs `(api, symbol_id)` pairs; C++ attribution
   produces those pairs naturally and should feed the same field.
   Scope guard: only if the join extension proves clean.
4. **Cache pruning for the dig** — mined declarations accumulate
   process-wide; a size-bounded LRU is probably sufficient. Not in
   scope until tier 2 lands.
