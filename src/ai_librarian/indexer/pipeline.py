"""The indexing pipeline: parse, classify imports, summarize, persist.

Stage order (each stage feeds the next; names, not numbers, are the
stable reference):

* **Parse** (ParseStage) — every source file through its language
  adapter. Per-file errors are logged and skipped.
* **Gate** (GateStage) — classify every import/include root.
* **WebSearch** (WebSearchStage) — describe unresolvable externals
  (seeded findings, search/fetch/summarize cycle, run-wide budget).
* **Graph** (GraphStage) — build SymbolGraph from CallEdge evidence,
  collapse SCCs, compute topological levels.
* **Summarize** (SummarizeStage) — level barriers with thread pool
  within a level; every SymbolMetadata upserted in one transaction.
* **GC** (GCStage) — remove symbols whose files no longer parse out.
* **Bookkeeping** (BookkeepingStage) — upsert_package, dep_tree_hash,
  import verdicts, deferred ledger, completion marker.
* **Stats** (`build_run_stats`) — assemble the run summary dict.

Design notes:

* *Why re-parse every run instead of trusting filestamps?* A stored
  size/mtime stamp matches trees that changed under the same stamp
  (``rsync -a``); more importantly the call graph needs `calls` data
  that `SymbolMetadata` deliberately does not carry (it is a search
  record, not a parse record). Parsing is cheap and deterministic;
  *LLM calls* are what the freshness logic must avoid. Per-file
  stamps (with content hash) are still written so a future watch mode
  can short-circuit the walk.
* *Why per-symbol side records (`index:<symbol_id>`)?* The freshness
  decision needs a summary-input fingerprint (a dependency's summary
  changes when its source changes) and `SymbolMetadata` is a frozen
  contract; a side KV record adds bookkeeping without schema churn.
* *Why is the import mapping not persisted across runs?* It is
  derivable in milliseconds and depends on mutable configuration
  (registry entries, newly indexed packages); persisting it would
  trade a real staleness hazard for negligible savings. The verdict
  for every raw import is returned in the run stats instead.
* *Why do extension-less bracket includes classify as KNOWN?*
  ``#include <vector>``-style headers are language-provided by
  definition; path-prefixed system includes (``eigen3/Eigen/Dense``)
  are checked against the ecosystem registry by their first segment.
* *Why is the class summary input hash include method summaries?*
  Editing a method body changes the method's summary; the class
  summary must then be refreshed too, or the index drifts out of sync
  with the code it describes.
* *Why is the websearch lane per-API now?* A root-level digest is a
  raw 2000-char excerpt whose top hit rarely targets the APIs the
  package actually calls, and every symbol re-derives API knowledge
  from it. One search per used API, LLM-summarized once into a global
  TTL cache (``websearch:api:{root}:{api}``), gives every package a
  crisp context line without re-searching or re-summarizing. Roots
  with no usage evidence keep the root-level search (no API to
  target); summary failures persist nothing so "summary present" ⇔
  "LLM verified".
"""

import logging

from ai_librarian.config.defaults import (
    INDEXER_DEFERRED_RETRY_ROUNDS,
    INDEXER_MAX_WORKERS,
)
from ai_librarian.indexer.bookkeeping_stage import BookkeepingStage
from ai_librarian.indexer.deferred import DeferredLedger
from ai_librarian.indexer.gate_stage import GateStage
from ai_librarian.indexer.gc_stage import GCStage
from ai_librarian.indexer.graph_stage import GraphStage
from ai_librarian.indexer.parse_stage import ParseStage
from ai_librarian.indexer.run_state import RunState
from ai_librarian.indexer.sources import session_cache_dir_for_store
from ai_librarian.indexer.stats import RunOutcome, build_run_stats
from ai_librarian.indexer.summarize import SummarizeStage
from ai_librarian.indexer.websearch_stage import WebSearchStage

# Central registration bootstrap: importing the adapter modules
# performs their `register_adapter` side effect; `get_adapter`
# dispatch stays empty without this.
from ai_librarian.parsing.adapters import ensure_adapters_registered

ensure_adapters_registered()

__all__ = [
    "IndexPipeline",
]

_LOG = logging.getLogger(__name__)


class IndexPipeline:
  """Drive one package through parse → gate → graph → summarize → GC → bookkeeping."""

  def __init__(self,
               store,
               gateway,
               package,
               workspace,
               max_workers=INDEXER_MAX_WORKERS,
               deferred_retry_rounds=INDEXER_DEFERRED_RETRY_ROUNDS,
               source_lookup_paths=(),
               websearch_config=None,
               web_searcher=None,
               fetch_url_fn=None,
               clang_session=None,
               compile_commands=None,
               compile_db_timeout_s=None,
               compile_db_max_groups=None,
               max_summary_chars=300,
               max_context_lines=15,
               parse_idle_timeout_s=120,
               parse_pool=None,
               env_include_dirs=(),
               env_cmake_env=None,
               manifests=()):
    self._package = package
    #: Item-level deferral ledger (repair-pass bookkeeping). Key is the
    #: tuple of the item's member ids, value carries reason ("llm",
    #: "embed" or "cascade:<member>"), attempts and the last error.
    #: Seeded from the persisted side record, pruned by GC, persisted
    #: back at run end so the next run repairs only what failed.
    #: The map itself and its lock live on the ledger object.
    self._deferred = DeferredLedger(store, package.package_id)
    self._build_stages(
        store,
        gateway,
        package,
        workspace,
        max_workers=max(1, int(max_workers)),
        # Extra worker rounds over still-deferred items
        # whose dependencies completed during the run;
        # heals transient LLM failures in-run.
        deferred_retry_rounds=max(0, int(deferred_retry_rounds)),
        source_lookup_paths=list(source_lookup_paths or ()),
        websearch_config=websearch_config,
        web_searcher=web_searcher,
        fetch_url_fn=fetch_url_fn,
        clang_session=clang_session,
        compile_commands=compile_commands,
        compile_db_timeout_s=compile_db_timeout_s,
        compile_db_max_groups=compile_db_max_groups,
        max_summary_chars=int(max_summary_chars),
        max_context_lines=max(1, int(max_context_lines)),
        parse_idle_timeout_s=float(parse_idle_timeout_s),
        parse_pool=parse_pool,
        env_include_dirs=list(env_include_dirs or ()),
        env_cmake_env=dict(env_cmake_env or {}),
        manifests=tuple(manifests or ()))

  def _build_stages(self,
                    store,
                    gateway,
                    package,
                    workspace,
                    max_workers,
                    deferred_retry_rounds,
                    source_lookup_paths,
                    websearch_config,
                    web_searcher,
                    fetch_url_fn,
                    clang_session,
                    compile_commands,
                    compile_db_timeout_s,
                    compile_db_max_groups,
                    max_summary_chars,
                    max_context_lines,
                    parse_idle_timeout_s,
                    parse_pool,
                    env_include_dirs=(),
                    env_cmake_env=None,
                    manifests=()):
    # Stages are constructed once, with their collaborators named
    # explicitly: each constructor is the stage's whole contract, so a
    # wiring mistake is a TypeError here instead of an AttributeError
    # halfway through a run.
    self._parse_stage = ParseStage(
        package,
        workspace,
        store,
        clang_session=clang_session,
        # Optional shared ParseWorkerPool. Concurrency-safe by design:
        # each leased child serves one request at a time on its own
        # pipe, so concurrent callers (parallel wave threads) never
        # share one.
        parse_pool=parse_pool,
        session_cache_dir=session_cache_dir_for_store(store),
        compile_commands=compile_commands,
        compile_db_timeout_s=compile_db_timeout_s,
        compile_db_max_groups=compile_db_max_groups,
        parse_idle_timeout_s=parse_idle_timeout_s,
        env_include_dirs=env_include_dirs,
        env_cmake_env=env_cmake_env,
        manifests=manifests)
    # Per-package adapter instances (one per language, carrying this
    # package's import roots) are built by the parse stage and
    # shared with the gate and graph stages, so every naming
    # decision for this package — parse, local view, call
    # resolution — is phrased against the same roots.
    package_adapters = self._parse_stage.adapters()
    self._gate_stage = GateStage(store,
                                 package,
                                 source_lookup_paths=source_lookup_paths,
                                 websearch_config=websearch_config,
                                 adapters=package_adapters,
                                 workspace=workspace)
    self._graph_stage = GraphStage(package, adapters=package_adapters)
    self._gc_stage = GCStage(store, package, self._deferred)
    self._bookkeeping_stage = BookkeepingStage(store, package, self._deferred)
    self._websearch_stage = WebSearchStage(package,
                                           store,
                                           gateway,
                                           websearch_config=websearch_config,
                                           web_searcher=web_searcher,
                                           fetch_url_fn=fetch_url_fn)
    self._summarize_stage = SummarizeStage(
        package,
        store,
        gateway,
        self._deferred,
        max_workers=max_workers,
        deferred_retry_rounds=deferred_retry_rounds,
        # compile_commands.json resolution,
        # resolved once per run, lazily on
        # the first C++ parse (parse stage).
        max_summary_chars=max_summary_chars,
        max_context_lines=max_context_lines)

  def run(self):
    """Index the package; returns a stats dict for logging/tests.

    Named stages in execution order (each stage feeds the next):

      Stage         Method               Inputs                       Output
      ------------  -------------------  ---------------------------  ------------------
      Parse         ParseStage.run       state.parse                  parse_results
      Gate          GateStage.run        state.gate + parse_results   ImportGate
      WebSearch     WebSearchStage.run   state (lane/usage/findings)  (side effects)
      Graph         GraphStage.run       parse_results                SymbolGraph
      Summarize     SummarizeStage.run   parse_results + graph +      base stats
                                         file_texts/usage/lanes/
                                         findings (explicit views)
      GC            GCStage.run          graph                        removed count
      Bookkeeping   BookkeepingStage.run gate_mapping + hash          (persistence)
      Stats         build_run_stats      RunOutcome bundle            stats dict

    Returns:
      dict: run summary stats (from build_run_stats).
    """
    state = RunState()
    # Parse: every source file through its language adapter.
    parse_results = self._parse_stage.run(state)
    # Gate: classify every import/include root.
    gate = self._gate_stage.run(state, parse_results)
    gate_mapping = dict(gate.mapping)
    # WebSearch: lane for unresolvable externals (seeding is internal
    # to the stage).
    self._websearch_stage.run(state)
    # Graph: build the symbol dependency graph (overloads
    # disambiguated package-wide).
    graph = self._graph_stage.run(parse_results)
    # Summarize: symbols in topological order.
    stats = self._summarize_stage.run(
        parse_results,
        graph,
        file_texts=state.parse.file_texts,
        usage=state.gate.usage,
        websearch_lanes=state.gate.websearch_lanes,
        websearch_findings=state.websearch.websearch_findings)
    # GC: prune stale symbols and stored files (source deleted/renamed).
    removed = self._gc_stage.run(graph, present_paths=state.parse.present_files)
    # Bookkeeping: persist tail-of-run records.
    dep_tree_hash = graph.dependency_tree_hash()
    self._bookkeeping_stage.run(gate_mapping, dep_tree_hash)
    # Build the run summary from the completed run outcome.
    return build_run_stats(
        RunOutcome(parse_data=state.parse,
                   gate_data=state.gate,
                   websearch_data=state.websearch,
                   base_stats=stats,
                   removed=removed,
                   dep_tree_hash=dep_tree_hash,
                   gate_mapping=gate_mapping,
                   deferred=self._deferred,
                   package_id=self._package.package_id))
