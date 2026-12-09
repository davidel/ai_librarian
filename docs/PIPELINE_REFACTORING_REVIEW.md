# Indexing Pipeline Refactoring Review and Improvement Plan

Status: **plan only — not implemented**

This document records:

1. the current state of the recently refactored
   `src/ai_librarian/indexer/pipeline.py` module and its stage seams;
2. the architectural findings from the review; and
3. a phased, behavior-preserving plan to tighten those seams.

It is intentionally written so work can be resumed safely if the
implementation is interrupted between phases.

No commit should be made until the diff has been reviewed and explicitly
approved. Commits must not be amended or squashed.

---

## 1. Project constraints and working rules

The plan is constrained by the project rules:

- Python code uses Google style formatting.
- Python indentation is two spaces.
- Python files are formatted with `yapf` using the project `.style.yapf`
  configuration through the dedicated formatting tool.
- Ruff is used to validate Python code.
- Ruff suppression annotations must not be added without asking first.
- **Python typing annotations are not allowed.**
- **Dataclasses are not allowed.**
- Plain classes with documented attributes are used instead when a
  small value/context object is needed.
- Tests must exercise public behavior and must not poke at
  underscore-prefixed internal interfaces.
- Each change should be shown as a diff, explained hunk by hunk, and
  reviewed before commit.
- Commits must not be amended or squashed.
- Commit messages must not contain `Co-Authored-By:` trailers.

The refactoring must be behavior-preserving unless a phase explicitly
records a reason to change behavior. The phases below are therefore
focused on API seams, ownership, and documentation, not on parsing,
LLM, websearch, graph, or storage algorithms.

---

## 2. Current architecture summary

`IndexPipeline` is now primarily a composition root and orchestrator.
The large former pipeline implementation has been split into focused
stage-oriented modules:

| Module | Responsibility |
| --- | --- |
| `src/ai_librarian/indexer/pipeline.py` | Public composition root, stage construction, orchestration, final stats assembly call |
| `src/ai_librarian/indexer/parse_stage.py` | Workspace walk, isolated parse execution, compile-database flag resolution, parse diagnostics |
| `src/ai_librarian/indexer/gate_stage.py` | Import/include classification, usage census, websearch lane assignment |
| `src/ai_librarian/indexer/websearch_stage.py` | Search/fetch/LLM-summary cycle for unresolvable externals and its cache/budget behavior |
| `src/ai_librarian/indexer/graph_stage.py` | Symbol collection, overload disambiguation, `SymbolGraph` construction |
| `src/ai_librarian/indexer/summarize.py` | Work-item ordering, prompting, LLM validation, persistence of summaries/embeddings, deferred repair rounds |
| `src/ai_librarian/indexer/gc_stage.py` | Removal of stale symbols and pruning of deferred-ledger entries |
| `src/ai_librarian/indexer/bookkeeping_stage.py` | Tail-of-run package/import/hash/deferred/completion persistence |
| `src/ai_librarian/indexer/run_state.py` | Mutable per-run state shared between stages |
| `src/ai_librarian/indexer/deferred.py` | Cross-run deferred summarize/embed retry ledger |
| `src/ai_librarian/indexer/stats.py` | Final run-statistics assembly |
| `src/ai_librarian/indexer/errors.py` | Canonical indexer exception types |

The actual execution order in `IndexPipeline.run()` is:

1. parse;
2. gate;
3. websearch;
4. graph;
5. summarize;
6. garbage collection;
7. bookkeeping;
8. final run-stats assembly.

Some documentation still describes the stages by number, and some
descriptions omit or misplace websearch. The implementation plan uses
stable stage names rather than fragile ordinal references.

---

## 3. Overall assessment

### 3.1 What is already good

The refactoring is a material improvement:

- `IndexPipeline` no longer contains the full implementation of every
  stage.
- Stage construction is explicit in the composition root.
- Per-run state is created fresh in `IndexPipeline.run()` rather than
  being stored on long-lived stage objects.
- `DeferredLedger` has a focused responsibility and thread-safe access.
- Parse isolation and compile-database handling have dedicated homes.
- `GCStage.run(graph)` is a particularly clean seam: an explicit graph
  input and a simple removed-count output.
- The gate's important failure behavior—persisting verdicts before
  raising `MissingDependenciesError`—is localized to the gate stage.

### 3.2 Main remaining problem

The code is now much better organized by module, but the contracts
between modules are still looser than the module layout suggests.

The central issue is `RunState`: it is a broad mutable object passed to
most stages. Its fields are grouped by comments, but ownership and
temporal ordering are conventions rather than structural properties of
the seams. Several stages also use a mixture of:

- explicit return values;
- mutation of `RunState`;
- constructor-injected collaborators;
- direct store side effects;
- pipeline-local variables.

That mixture makes stage behavior harder to understand from its
signature alone and makes isolated stage testing less direct.

---

## 4. Detailed findings

### Finding 1: `RunState` is a shared mutable bag

`RunState` contains fields produced by several stages:

- parse stage:
  - `file_texts`;
  - `module_headers`;
  - `system_include_dirs`;
  - parse errors and exceptions;
  - `zero_symbol_files`;
  - `resolve_events`;
  - flag-resolution outputs.
- gate stage:
  - `usage`;
  - `declared_roots_by_file`;
  - declared-attribution counters;
  - `websearch_lanes`.
- websearch stage:
  - `websearch_findings`;
  - search counters and cache/budget counters.
- summarize stage:
  - `graph_symbols`;
  - `summaries`;
  - `item_reverse_deps`.

Comments document the intended producer for each group, but any stage
receiving `RunState` can read or write any field. This creates hidden
temporal coupling: a stage may appear to need only “state” while
actually requiring several earlier stages to have run in a precise
order.

There are also ownership inconsistencies:

- `SummarizeStage.run()` overwrites `state.module_headers` even though
  `RunState` documentation associates `module_headers` with the parse
  stage.
- `SummarizeStage.run()` overwrites `state.graph_symbols` with
  `graph.symbols`, making the earlier `GraphStage` write redundant.
- `declared_roots_by_file` is initialized as a list (`[]`) but is used
  by the gate as a mapping. The initial value should be investigated
  and corrected to match its actual contract.

### Finding 2: Stage `run()` signatures do not follow one seam convention

Current entry points include:

- `ParseStage.run(state)`;
- `GateStage.run(state, parse_results)`;
- `WebSearchStage.run(state)`;
- `GraphStage.run(state, parse_results)`;
- `SummarizeStage.run(state, parse_results, graph)`;
- `GCStage.run(graph)`;
- `BookkeepingStage.run(state, graph, gate_mapping, removed,
  dep_tree_hash, stats)`.

The differences are partly justified by different stage inputs, but
the output convention is inconsistent:

- Parse returns parse results and mutates state.
- Gate returns an `ImportGate` and mutates state.
- WebSearch communicates through state.
- Graph returns a graph and mutates state.
- Summarize returns stats and mutates state.
- GC returns a count and does not accept state.
- Bookkeeping currently returns `removed`, although that value is
  produced by GC and is not a bookkeeping product.

A reader should be able to infer the major inputs, outputs, and side
effects of a stage without reading the entire implementation.

### Finding 3: `BookkeepingStage.run()` receives several unused arguments

Inspection of `BookkeepingStage.run()` shows that it does not use:

- `state`;
- `graph`;
- `stats`.

It uses `dep_tree_hash` and `gate_mapping`, performs store and
deferred-ledger persistence using constructor-injected collaborators,
and returns `removed` unchanged.

Therefore `removed` passes through bookkeeping only so the pipeline
can subsequently pass it to `build_run_stats`. That is an accidental
coupling between GC, bookkeeping, and stats reporting.

The bookkeeping seam should be narrowed to the artifacts it actually
persists.

### Finding 4: `GraphStage` has an unused constructor dependency and redundant state output

`GraphStage.__init__` stores `package`, but the stage implementation
does not use `self._package`. The constructor parameter should be
removed unless a future, concrete graph-stage responsibility needs it.

`GraphStage.run()` also writes:

```python
state.graph_symbols = {s.symbol_id: s for s in symbols}
```

`SummarizeStage.run()` later overwrites that field with:

```python
state.graph_symbols = graph.symbols
```

The graph stage already returns the graph explicitly. Its state write
is therefore redundant as a pipeline contract and should be removed.
Summarize can obtain symbols from the graph, as it already does.

### Finding 5: Websearch seeding leaks stage storage details into the pipeline

Before calling `WebSearchStage`, `IndexPipeline.run()`:

1. reads the package's persisted `websearch_findings` side record;
2. filters out per-API keys containing `"|"`;
3. assigns the filtered mapping to `state.websearch_findings`.

That logic knows websearch storage keys and key encoding. It belongs
inside `WebSearchStage` or a websearch-owned preparation step. The
pipeline should sequence the stage, not prepare stage-specific storage
representations.

### Finding 6: `SummarizeStage`'s external state needs are narrower than its signature suggests

`SummarizeStage.run(state, parse_results, graph)` uses `RunState` for
two different purposes:

1. internal summarize working data:
   - summaries produced during the run;
   - reverse dependency data;
   - graph-symbol and module-header views used by helpers.
2. genuinely external run inputs:
   - `file_texts`;
   - usage data;
   - websearch lanes;
   - websearch findings.

The external inputs can be passed explicitly. The internal working
data can be owned by a private summarize context created inside
`SummarizeStage.run()`.

This distinction matters because summarize helpers are invoked from
worker threads. Object identity and shared mutable dictionaries must
be preserved where current threading behavior depends on them.

### Finding 7: Pipeline constructor work is mixed between storage and wiring

`IndexPipeline.__init__` currently:

- stores most constructor arguments;
- normalizes selected numeric options;
- constructs `DeferredLedger`;
- derives the clang session-cache directory from `store.path`;
- constructs all stages;
- forwards feature-specific options to stages.

This is acceptable for a composition root, but two details should be
separated:

1. stage construction can move to a private `_build_stages()` helper
   so storage/normalization and object-graph assembly are easier to
   distinguish;
2. pipeline fields stored only for forwarding should be removed after
   a grep-verified check that they are not used elsewhere.

The session-cache derivation currently couples the pipeline to a
concrete store attribute:

```python
getattr(store, "path", None)
```

`src/ai_librarian/indexer/sources.py` already owns
`SESSION_CACHE_DIRNAME`, so the derivation helper belongs there. That
does not necessarily require changing the store interface in this
refactor, but the coupling should at least be removed from the
orchestrator.

### Finding 8: Stage helper methods are more public than their intended contracts

Several methods on `ParseStage` and `SummarizeStage` are public by
name but appear to be internal implementation helpers. Examples in
`ParseStage` include:

- `probed_system_include_dirs`;
- `record_flag_degradation`;
- `flag_groups_for`;
- `session_parse`;
- `run_parse`;
- `rescue_parse`.

Examples in `SummarizeStage` include work-item construction, prompt
construction, web-context lookup, member persistence, and metadata
construction helpers.

These should be audited and, where internal, renamed with a leading
underscore. The project testing rule—do not poke at underscore-prefixed
internals—makes this distinction important.

There is one known test exception to resolve during implementation:
`tests/python/test_parse_isolation.py` subclasses `ParseStage` and
calls `rescue_parse` directly. The preferred resolution is to rewrite
that test to exercise rescue behavior through the public
`ParseStage.run()` seam with a fake parse pool/runner, rather than
keeping a public method solely for the test.

### Finding 9: Stats assembly has a broad, duplicated argument seam

`build_run_stats()` accepts a large collection of run artifacts,
including the full `RunState`, base summarize stats, GC's removed
count, dependency-tree hash, gate mapping, deferred ledger, and
package identifier.

Bookkeeping receives a similarly broad but not identical collection.
The same final run outcome is therefore represented by two different
long positional argument lists.

A plain outcome/bundle object owned by `stats.py` would give the final
reporting step one named contract. The stats dictionary keys are also
a compatibility surface for `cli.py` and tests and should remain
unchanged; their producers should be inventoried.

### Finding 10: Documentation has drifted from execution order

Documentation and comments need alignment in at least these places:

- the module docstring in `pipeline.py`;
- the stage table in `IndexPipeline.run()`;
- numbered references such as “stage 5” and “stage 7”;
- `stats.py`, whose module docstring omits `package_id` from the
  documented `build_run_stats` signature;
- `errors.py`, which says exception types are re-exported by
  `pipeline.py` even though `pipeline.py`'s `__all__` contains only
  `IndexPipeline` and current callers import from `errors`; and
- `run_state.py`, especially field ownership and the actual shape of
  `declared_roots_by_file`.

Stable stage names should be preferred over ordinal numbers in
long-lived documentation.

### Finding 11: Deferred-ledger lifecycle is distributed

`DeferredLedger` is now well encapsulated, but its lifecycle spans
several stages:

1. seeded from the store;
2. mutated by summarize;
3. pruned by GC;
4. persisted by bookkeeping;
5. counted by stats assembly.

That lifecycle should be documented centrally in `deferred.py` so
readers do not need to reconstruct it from the pipeline.

### Finding 12: Adapter registration is a documented side effect

`pipeline.py` imports `cpp_adapter` and `python_adapter` for their
registration side effects. This is explicit and commented, so it is
not accidental. Nevertheless, importing the pipeline changes global
adapter dispatch behavior.

Redesigning the adapter registry is outside this plan. At most, the
existing comment should remain accurate and the imports should not be
made less visible.

---

## 5. Target seam model

The target is not a generic stage framework. It is a set of explicit,
stage-specific contracts.

Conceptually, after the refactor:

| Stage | Inputs | Explicit output | Documented side effects |
| --- | --- | --- | --- |
| Parse | Parse-owned run data and constructor collaborators | `parse_results` | Parse diagnostics and flag-resolution data recorded in parse-owned state; per-file stamps written through existing parse behavior |
| Gate | Gate-owned run data, parse results, system include dirs, resolve events | `ImportGate` | Usage/lane/attribution outputs recorded in gate-owned state; verdicts persisted on relevant success/failure paths |
| WebSearch | Websearch-owned run data, lanes, usage | None required at the seam | Seeds findings internally; searches/fetches/summarizes; persists findings and updates counters |
| Graph | Parse results | `SymbolGraph` | None beyond graph construction |
| Summarize | Private summarize context, parse results, graph, file texts, usage, lanes, findings | Base stats dictionary | Symbol/summary persistence, deferred-ledger updates, summaries produced during the run |
| GC | Graph | Removed count | Deletes stale store rows; prunes deferred ledger |
| Bookkeeping | Gate mapping, dependency-tree hash | None | Writes package record, hash, import verdicts, deferred ledger, completion marker |
| Stats | Named reporting/outcome inputs | Final stats dictionary | Logs headline run summary |

Important seam rules:

1. A stage should not receive the full run state when it needs only a
   specific slice or artifact.
2. A stage's major outputs should be returned explicitly when they are
   pipeline artifacts.
3. Stage-owned working data should not be confused with data produced
   for later stages.
4. Side effects should be documented in the stage docstring.
5. `removed` should flow from GC to stats, not through bookkeeping.
6. The graph should be the source for graph symbols; summarize should
   not depend on a redundant graph-stage state write.
7. Websearch storage-key details should remain inside websearch.
8. Public stage surfaces should consist of the constructor, `run()`,
   and only deliberately public helpers.

No typing annotations or dataclasses are introduced by this model.
Small plain classes may be used for grouped run data and for the final
stats/reporting bundle.

---

## 6. Implementation principles

### 6.1 Behavior preservation

Each phase should preserve:

- stage execution order;
- store keys and record shapes;
- stats dictionary keys and values;
- exception types and failure-path persistence;
- parse rescue behavior;
- compile-database fallback behavior;
- websearch seeding/filtering behavior;
- summarize thread-worker sharing behavior;
- deferred-ledger seeding, pruning, persistence, and counting;
- CLI-visible behavior.

### 6.2 Incremental migration

`RunState` should not be replaced in one risky rewrite. The plan
introduces stage-owned slices first, migrates stages incrementally,
and only then removes the broad shared-state dependency from stages
that no longer need it.

### 6.3 Mechanical changes should stay mechanical

Slice migration will involve many `state.<field>` accesses. Those
updates should be separated from logic changes so review diffs remain
readable.

### 6.4 Tests use public seams

New or rewritten tests should use:

- `IndexPipeline.run()` for integration behavior;
- stage constructors and `run()` methods for focused stage behavior;
- fake stores, gateways, searchers, fetch functions, parse
  collaborators, and other public collaborators.

Tests should not call underscore-prefixed stage helpers.

### 6.5 Review and commit protocol

For every phase:

1. implement only that phase;
2. run formatting and Ruff;
3. run relevant tests;
4. show the complete diff;
5. explain every hunk and the reason for it;
6. wait for review approval;
7. commit only after approval;
8. never amend or squash the commit.

---

## 7. Phased implementation plan

## Phase 0: Baseline and seam inventory

### Goal

Establish a verified starting point and an authoritative inventory of
stage inputs, outputs, state ownership, side effects, and exceptions.

### Work

1. Run the currently relevant indexer tests on the unmodified tree.
2. Run Ruff on the indexer modules in scope.
3. Record the passing baseline.
4. Inventory, for each stage:
   - constructor parameters;
   - `run()` parameters;
   - return value;
   - `state.*` reads;
   - `state.*` writes;
   - store reads and writes;
   - exceptions intentionally raised;
   - failures intentionally recorded or logged.
5. Inventory the final stats dictionary:
   - every key;
   - producing stage or function;
   - consumers in `cli.py` and tests.
6. Verify ambiguous ownership issues, especially:
   - `module_headers`;
   - `graph_symbols`;
   - `declared_roots_by_file`;
   - websearch findings;
   - summarize-only working data.

### Likely files inspected

- `src/ai_librarian/indexer/pipeline.py`
- `src/ai_librarian/indexer/run_state.py`
- all stage modules
- `src/ai_librarian/indexer/stats.py`
- `src/ai_librarian/indexer/deferred.py`
- `src/ai_librarian/cli.py`
- relevant tests under `tests/python/`

### Verification

- Baseline test results recorded.
- Seam inventory is consistent with grep/read inspection.
- No production code changes in this phase unless needed only to
  record the baseline outside source files.

### Exit criteria

- Current behavior is known to pass.
- Every later phase can identify whether a change is mechanical,
  contract-tightening, or behavioral.

---

## Phase 1: Remove dead parameters from graph and bookkeeping seams

### Goal

Make the two clearest seam corrections without changing behavior.

### Work

#### Graph stage

1. Remove the unused `package` parameter from `GraphStage.__init__`.
2. Remove the `package` argument from its construction in
   `IndexPipeline`.
3. Change `GraphStage.run(state, parse_results)` to
   `GraphStage.run(parse_results)`.
4. Remove the redundant `state.graph_symbols` assignment.
5. Update the graph-stage docstring to describe explicit graph output
   and absence of state mutation.
6. Confirm summarize derives symbols from `graph.symbols`, as it
   already does.

#### Bookkeeping stage

1. Change `BookkeepingStage.run()` from:

   ```python
   def run(self, state, graph, gate_mapping, removed, dep_tree_hash, stats):
   ```

   to a seam containing only the artifacts it persists, initially:

   ```python
   def run(self, gate_mapping, dep_tree_hash):
   ```

2. Remove unused parameters:
   - `state`;
   - `graph`;
   - `removed`;
   - `stats`.
3. Remove `return removed`; `run()` should return `None`.
4. Update the pipeline so `removed` flows directly from GC to stats
   assembly.
5. Update bookkeeping documentation to list only actual side effects:
   - package upsert;
   - dependency-tree-hash record;
   - import-verdict record;
   - deferred-ledger persistence;
   - completion marker.

### Likely files changed

- `src/ai_librarian/indexer/graph_stage.py`
- `src/ai_librarian/indexer/bookkeeping_stage.py`
- `src/ai_librarian/indexer/pipeline.py`
- focused tests, if added

### Tests

- Existing pipeline integration tests.
- A focused bookkeeping test through its public constructor and
  `run()` seam using a fake/recording store and deferred ledger.
- A focused graph-stage test using fabricated parse results and
  verifying the returned graph.

### Risks

- `SummarizeStage` currently overwrites `state.graph_symbols`; verify
  no other code depends on the graph stage's earlier write.
- Bookkeeping write order must remain unchanged.

### Exit criteria

- No unused graph/bookkeeping seam parameters remain.
- `removed` no longer passes through bookkeeping.
- Relevant tests pass after formatting and Ruff.

---

## Phase 2: Move websearch findings seeding into `WebSearchStage`

### Goal

Remove websearch storage-key knowledge from `IndexPipeline`.

### Work

1. Add a private `WebSearchStage` preparation helper that:
   - reads `pkg:<package_id>:websearch_findings`;
   - handles a missing record;
   - filters out per-API keys containing `"|"`;
   - stores the resulting bare-root findings in websearch-owned run
     data.
2. Call that helper at the correct point in `WebSearchStage.run()`.
3. Remove the seeding comprehension from `IndexPipeline.run()`.
4. Preserve the current timing:
   - gate has completed;
   - lane/usage data is available;
   - seeding happens before the websearch stage uses findings.
5. Document the reason for bare-root filtering in websearch, not in
   the pipeline: an expired per-API cache record must not be
   resurrected through the per-package findings snapshot.

### Likely files changed

- `src/ai_librarian/indexer/websearch_stage.py`
- `src/ai_librarian/indexer/pipeline.py`
- focused websearch tests, if added

### Tests

- Existing websearch pipeline tests.
- Focused public-seam test:
  - fake store returns both bare-root and `root|api` findings;
  - no active websearch lanes require searches;
  - resulting persisted findings contain only bare-root entries.

### Risks

- Seeding must happen before any code path reads findings.
- Store side-record shape must not change.

### Exit criteria

- `IndexPipeline.run()` contains no websearch key-format logic.
- Websearch findings behavior remains unchanged.

---

## Phase 3: Split `RunState` into stage-owned slices

### Goal

Replace one broad mutable object with grouped, stage-owned run data
while migrating incrementally.

### Work

1. Introduce plain slice classes in `run_state.py`, for example:
   - `ParseRunData`;
   - `GateRunData`;
   - `WebSearchRunData`.
2. Move fields into the slice owned by the producing stage.
3. Document each field's:
   - producer;
   - consumers;
   - lifecycle;
   - meaning.
4. During transition, `RunState` may compose the slices so stages can
   be migrated one group at a time.
5. Migrate parse and gate accesses first.
6. Migrate websearch accesses next.
7. Migrate summarize-related shared inputs later in Phase 4.
8. Fix `declared_roots_by_file` initialization to match its mapping
   use, expected to be `{}` rather than `[]`, after verifying all
   consumers.
9. Remove obsolete compatibility attributes only after grep confirms
   no remaining users.

### Proposed ownership

#### Parse-owned

- `file_texts`
- parse-stage module-header inputs where genuinely parse-owned
- `system_include_dirs`
- parse errors
- parse exceptions
- `zero_symbol_files`
- `resolve_events`
- flag groups
- flag source
- compile-database fallbacks

The final ownership of `module_headers` must follow the Phase 0
inventory. Current code has summarize overwrite it, so it may belong
to summarize's private context rather than parse-owned state.

#### Gate-owned

- `usage`
- `declared_roots_by_file`
- `cpp_declared_edges`
- `cpp_attributed_calls`
- `websearch_lanes`

#### Websearch-owned

- `websearch_findings`
- `searches_this_run`
- websearch call/cache/summary/not-found/budget counters

#### Summarize-private

- summaries produced in the current run
- item reverse dependencies
- any graph-symbol/module-header working views needed internally

Summarize-private data should move in Phase 4 rather than becoming a
public `RunState` slice.

### Likely files changed

- `src/ai_librarian/indexer/run_state.py`
- `src/ai_librarian/indexer/parse_stage.py`
- `src/ai_librarian/indexer/gate_stage.py`
- `src/ai_librarian/indexer/websearch_stage.py`
- `src/ai_librarian/indexer/pipeline.py`
- `src/ai_librarian/indexer/stats.py`
- focused tests, if a slice-level test is useful through a public
  stage seam

### Migration order

1. Add slices with the same initial field values.
2. Migrate parse-stage writes.
3. Migrate gate-stage reads/writes.
4. Migrate websearch reads/writes.
5. Migrate stats reads.
6. Remove old flat attributes when no users remain.

Each migration step should be independently reviewable. If the work
must be split into multiple commits, slice-by-slice commits are
preferred to one large mechanical rewrite.

### Risks

- Aliasing: some code may retain references to dictionaries/lists.
  Migration must preserve object identity where later stages or worker
  threads expect the same mutable objects.
- Field defaults: replacing a list with a mapping for
  `declared_roots_by_file` must be verified against every gate path,
  including empty-parse and non-C++ paths.
- Stats output must remain byte-for-byte equivalent in keys and
  values for equivalent runs.

### Exit criteria

- No stage receives unrelated stage slices through its normal seam if
  that separation has been completed for its phase.
- `RunState` is either a thin composition of slices or removed where
  stages now use explicit inputs/outputs.
- Relevant tests pass.

---

## Phase 4: Make stage inputs explicit and remove `RunState` from summarize

### Goal

Complete the contract-tightening started by slicing state.

### Work

#### Gate stage

Pass only the gate inputs it needs, conceptually:

```python
gate_stage.run(gate_data, parse_results, system_include_dirs,
               resolve_events)
```

Final parameter grouping may use the parse slice instead of separate
arguments, but the gate should not receive unrelated websearch or
summarize state.

#### Websearch stage

Pass only:

- websearch-owned data;
- websearch lanes;
- usage data.

Its findings seeding becomes internal as completed in Phase 2.

#### Summarize stage

1. Create a private summarize context object inside
   `SummarizeStage.run()`.
2. Move internally owned working data into that context:
   - current-run summaries;
   - item reverse dependencies;
   - graph symbols derived from `graph.symbols`;
   - module-header view derived from parse results.
3. Pass read-only or explicitly shared external views:
   - file texts;
   - usage;
   - websearch lanes;
   - websearch findings.
4. Update summarize helpers to accept the private context rather than
   `RunState`.
5. Preserve sharing of the same context/dictionaries across worker
   threads.
6. Remove `RunState` from `SummarizeStage`'s public seam entirely.

### Likely files changed

- `src/ai_librarian/indexer/summarize.py`
- `src/ai_librarian/indexer/gate_stage.py`
- `src/ai_librarian/indexer/websearch_stage.py`
- `src/ai_librarian/indexer/pipeline.py`
- `src/ai_librarian/indexer/run_state.py`
- focused stage tests where practical

### Risks

- Summarize is threaded; do not accidentally copy dictionaries that
  workers are expected to share.
- Prompt construction reads file texts and websearch findings; ensure
  the same objects, not snapshots taken at the wrong time, are passed.
- Deferred repair rounds depend on summaries being updated in shared
  state during the run.

### Exit criteria

- `SummarizeStage` no longer imports or accepts `RunState`.
- Gate and websearch accept only their relevant slices/artifacts.
- Existing summarize, deferred, freshness, cascade, and websearch
  context tests pass.

---

## Phase 5: Introduce a named final-outcome bundle for stats

### Goal

Replace the duplicated broad argument lists used by bookkeeping and
stats assembly with one explicit final reporting contract.

### Work

1. Define a plain outcome class in `stats.py` containing exactly the
   inputs needed to build final stats, such as:
   - parse slice;
   - gate slice;
   - websearch slice;
   - base summarize stats;
   - removed count;
   - dependency-tree hash;
   - gate mapping;
   - deferred ledger;
   - package identifier.
2. Construct the bundle with keyword arguments in
   `IndexPipeline.run()`.
3. Change `build_run_stats()` to consume the bundle.
4. Keep bookkeeping narrowed as in Phase 1; do not pass the full
   outcome bundle to bookkeeping unless it needs all of it.
5. Ensure `build_run_stats()` still copies base stats before adding
   final keys.
6. Document stats keys and their producers in `stats.py`.
7. Freeze the external stats dictionary shape.

### Likely files changed

- `src/ai_librarian/indexer/stats.py`
- `src/ai_librarian/indexer/pipeline.py`
- tests asserting final stats keys/values

### Risks

- CLI code consumes stats keys such as compile-database fallbacks.
- Tests may assert exact dictionaries or selected keys.
- Logging in `build_run_stats()` must remain equivalent.

### Exit criteria

- Stats assembly has one named input contract.
- No positional seven-argument reporting seam remains.
- Final stats keys and values are unchanged.

---

## Phase 6: Clean up the `IndexPipeline` composition root

### Goal

Separate pipeline storage/normalization from stage object-graph
construction and remove forwarding-only state.

### Work

1. Extract stage construction into a private `_build_stages()` method
   or equivalent private helper.
2. Keep the public `IndexPipeline.__init__` signature unchanged.
3. Grep-verify every pipeline field:
   - retain fields used by `run()` or `_build_stages()`;
   - remove fields stored solely for forwarding after they have been
     passed to a stage.
4. Move session-cache-directory derivation into
   `src/ai_librarian/indexer/sources.py`, alongside
   `SESSION_CACHE_DIRNAME`.
5. Have the pipeline call that helper rather than inspecting
   `store.path` directly.
6. Update stage wiring to keyword arguments for optional
   configuration where doing so improves readability.
7. Keep adapter registration side-effect imports visible and
   documented; registry redesign is out of scope.

### Likely files changed

- `src/ai_librarian/indexer/pipeline.py`
- `src/ai_librarian/indexer/sources.py`
- possibly stage constructor call sites only

### Risks

- Some pipeline fields may be used indirectly by tests or external
  callers despite underscore naming. They are private by convention,
  but grep `src/`, `tests/`, and `scripts/` before removal.
- Session-cache location must remain identical for filesystem-backed
  stores and `None` for in-memory/missing-path stores.

### Exit criteria

- `__init__` reads as storage/normalization followed by one wiring
  step.
- Pipeline does not inspect concrete store path representation.
- Public constructor behavior is unchanged.

---

## Phase 7: Privatize internal stage helper methods

### Goal

Make each stage's public surface consist only of its constructor,
`run()`, and genuinely public helpers.

### Work

1. Grep all `src/`, `tests/`, and `scripts/` usages of candidate
   helper methods.
2. Rename internal-only `ParseStage` helpers with a leading
   underscore, potentially including:
   - `probed_system_include_dirs`;
   - `record_flag_degradation`;
   - `flag_groups_for`;
   - `session_parse`;
   - `run_parse`;
   - `rescue_parse`.
3. Rename internal-only `SummarizeStage` helpers with a leading
   underscore, potentially including:
   - work-item construction;
   - item processing;
   - prompt construction;
   - web-context lookup;
   - module/source context blocks;
   - member persistence;
   - member-metadata construction.
4. Audit `WebSearchStage` helpers similarly; most are already private.
5. Do not rename a helper that is a deliberate public extension point
   without documenting why it remains public.

### Known test migration

`tests/python/test_parse_isolation.py` currently subclasses
`ParseStage` and calls `rescue_parse` directly. Rewrite that test so
rescue behavior is exercised through the public `ParseStage.run()`
seam using a fake parse pool/runner or another public collaborator.

The rewritten test must still prove:

- rescue sends work through the isolated runner;
- the request contains the expected file/source/package-root data;
- the returned symbols are those produced by the fake adapter/runner.

### Likely files changed

- `src/ai_librarian/indexer/parse_stage.py`
- `src/ai_librarian/indexer/summarize.py`
- possibly `src/ai_librarian/indexer/websearch_stage.py`
- `tests/python/test_parse_isolation.py`

### Risks

- Renames are mechanical but can break external scripts if a helper
  was unintentionally relied upon. Grep must include `scripts/`.
- Private methods used via `self` remain straightforward renames.

### Exit criteria

- No internal-only stage helper remains public solely because it was
  historically named that way.
- No test calls an underscore-prefixed stage helper.

---

## Phase 8: Documentation alignment

### Goal

Make documentation match the implemented execution order and seams.

Some documentation updates should be folded into the phase that
changes the relevant code. This phase is the final consistency sweep.

### Work

1. In `pipeline.py`:
   - list stages in actual execution order;
   - include websearch between gate and graph;
   - prefer stage names over fragile numbers;
   - document major stage inputs/outputs accurately.
2. In `run_state.py`, or its replacement slice module:
   - document producer, consumers, and lifecycle for remaining
     fields;
   - remove references to deleted flat attributes.
3. In `stats.py`:
   - correct the documented `build_run_stats` signature or replace it
     with the Phase 5 bundle description;
   - document the stats key inventory and producers;
   - remove “stage 7” wording if numbered references are eliminated.
4. In `summarize.py`:
   - replace “stage 5” references with the summarize stage name where
     long-lived documentation is concerned.
5. In `bookkeeping_stage.py`:
   - remove stale references to passing `state`, `graph`, `removed`,
     or stats if Phase 1 has narrowed the seam.
6. In `errors.py`:
   - remove the stale claim that exceptions are re-exported by
     `pipeline.py`, unless re-exports are deliberately restored.
7. In `deferred.py`:
   - document the full ledger lifecycle:
     seed → summarize mutation → GC prune → bookkeeping persist →
     stats count.
8. In `gate_stage.py`:
   - document failure-path verdict persistence next to the public
     `run()` contract.
9. In `gc_stage.py`:
   - document deferred pruning as an explicit side effect.

### Likely files changed

- documentation strings/comments in the indexer modules listed above

### Exit criteria

- No documentation contradicts execution order or current signatures.
- Stage numbers are not used as the primary cross-reference mechanism.
- Ownership and lifecycle statements match the code.

---

## Phase 9: Focused stage tests and final validation

### Goal

Ensure the improved seams are exercised directly, not only through
end-to-end pipeline tests.

### Work

Add or rewrite focused tests through public stage seams where they
provide value not already covered by integration tests:

1. Graph stage:
   - fabricated parse results;
   - overload disambiguation still applied by the delegated graph
     utilities;
   - returned graph contains expected symbols.
2. Bookkeeping stage:
   - fake/recording store;
   - fake deferred ledger or recording collaborator;
   - verify package, hash, imports, deferred persistence, and
     completion marker write order.
3. Websearch seeding:
   - bare-root versus per-API finding keys;
   - missing side record.
4. Gate stage:
   - fabricated parse results;
   - missing-dependency failure still persists verdicts before
     raising.
5. Summarize stage:
   - public `run()` with fake gateway/store/deferred ledger;
   - external inputs supplied explicitly;
   - no test access to private helpers.
6. Parse isolation:
   - rescue behavior through public `ParseStage.run()` as described
     in Phase 7.

### Validation commands

The exact commands should follow the project's existing test setup.
At minimum, for each phase run:

- Ruff on changed Python files;
- yapf formatting through the dedicated formatting tool;
- relevant focused tests;
- the main indexer pipeline tests.

Relevant test files include, as applicable:

- `tests/python/test_indexer_pipeline.py`
- `tests/python/test_parse_isolation.py`
- `tests/python/test_parse_pool.py`
- `tests/python/test_cpp_declared_attribution.py`
- `tests/python/test_compile_db_fallback_stats.py`
- `tests/python/test_e2e3_fixes.py`

Before the final review, run the full Python test suite.

### Exit criteria

- Full test suite passes.
- Ruff passes on changed files.
- Formatting passes with the project yapf configuration.
- No test relies on underscore-prefixed stage internals.
- Final diff is reviewed hunk by hunk before any final commit
  approval.

---

## 8. Explicitly out of scope

The following are not part of this plan:

- adding Python typing annotations;
- adding dataclasses;
- introducing a generic stage framework or mandatory stage base class;
- changing the public `IndexPipeline` constructor signature;
- redesigning the language-adapter registry;
- changing parsing algorithms;
- changing compile-database resolution behavior;
- changing LLM prompts or summarize/repair algorithms;
- changing websearch search/fetch/cache algorithms;
- changing store schemas or record keys;
- changing the final stats dictionary shape;
- changing exception types;
- changing CLI behavior;
- splitting `SummarizeStage` into multiple collaborators unless a
  later, separately reviewed need appears.

---

## 9. Risk register

| Risk | Guard |
| --- | --- |
| Summarize worker threads lose shared state after context extraction | Preserve object identity; run deferred/freshness/cascade tests |
| Gate failure stops persisting verdicts | Keep gate failure-path behavior and test it explicitly |
| Bookkeeping write order changes | Preserve write sequence; focused recording-store test |
| Websearch findings resurrect expired per-API data | Preserve bare-root seeding/filter behavior inside websearch |
| Stats keys change accidentally | Phase 0 key inventory; final stats tests |
| `declared_roots_by_file` shape change breaks a path | Grep all consumers; test Python and C++ gate paths |
| Session-cache directory changes | Helper equivalence tests/manual verification for memory and file stores |
| Helper renames break scripts/tests | Grep `src/`, `tests/`, and `scripts/` before renaming |
| Large mechanical diff becomes unreviewable | Slice migration by stage and phase; no logic changes mixed into renames |

---

## 10. Suggested commit sequence

Commits should remain small and separately reviewable. A possible
sequence is:

1. `refactor(indexer): remove dead graph and bookkeeping seam parameters`
2. `refactor(indexer): move websearch findings seeding into websearch stage`
3. `refactor(indexer): slice run state by owning stage`
4. `refactor(indexer): pass explicit gate and websearch inputs`
5. `refactor(indexer): give summarize a private run context`
6. `refactor(indexer): bundle final stats inputs`
7. `refactor(indexer): extract pipeline stage wiring`
8. `refactor(indexer): privatize internal stage helpers`
9. `docs(indexer): align pipeline stage documentation`
10. `test(indexer): cover stage seams through public run methods`

The exact subjects can be adjusted during review. No commit in this
sequence should be created until its diff has been shown and approved.
Do not amend or squash commits.

---

## 11. Resumption checklist

If implementation is interrupted, resume by checking:

1. Which phase was in progress?
2. Is the working tree clean for that phase, partially implemented,
   or already tested?
3. Has the diff for that phase been shown for review?
4. Has the phase been explicitly approved for commit?
5. Do formatting, Ruff, and relevant tests pass?
6. Has any phase accidentally changed behavior outside its scope?

Then continue with the next unfinished phase rather than restarting
the whole refactor.

---

## 12. Approval state

- Detailed review: complete.
- Improvement plan: recorded in this document.
- Implementation: **not started**.
- Code changes: **none authorized by this document alone**.
- Next action: review this plan, revise if necessary, and explicitly
  authorize implementation of a selected phase.
