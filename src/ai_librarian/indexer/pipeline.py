"""The indexing pipeline: parse, classify imports, summarize, persist.

Stage order (each stage feeds the next):

1. **Parse** every source file through its language adapter. Per-file
   errors are logged and skipped (the failure policy: skip+warn+tally,
   never crash the run).
2. **Import gate** — classify every import/include root: INTERNAL
   (package-internal module or an already-indexed package), KNOWN
   (ecosystem registry, Python stdlib, or C++ language headers), or
   EXTERNAL. The default policy halts *before any symbol LLM call*
   when unresolved externals remain; a later `--auto-index` converts
   some of these into recursive indexing targets instead.
3. **Graph** — build the SymbolGraph from CallEdge evidence, collapse
   SCCs, compute topological levels so clusters summarize bottom-up.
4. **Summarize** — level barriers with a thread pool *within* a level
   (same-level clusters cannot depend on each other, so same-level
   concurrency is race-free by construction). A whole SCC is one LLM
   call; a class summarizes after its methods, with their summaries in
   context. Every produced `SymbolMetadata` is upserted in a single
   transaction immediately after its call, so a crash resumes without
   redundant LLM spend.
5. **GC** — symbols still stored for this package whose files no
   longer parse out of the tree are removed.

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
* *Why does the class summary input hash include method summaries?*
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
import os

from ai_librarian.config.defaults import (
    INDEXER_DEFERRED_RETRY_ROUNDS,
    INDEXER_MAX_WORKERS,
)
from ai_librarian.indexer.deferred import DeferredLedger
from ai_librarian.indexer.errors import MissingDependenciesError
from ai_librarian.indexer.graph import SymbolGraph
from ai_librarian.indexer.import_gate import (
    IMPORT_EXTERNAL,
    IMPORT_EXTERNAL_UNRESOLVABLE,
    IMPORT_INTERNAL,
    ImportGate,
    resolve_external_source,
)
from ai_librarian.indexer.include_index import build_reverse_index
from ai_librarian.indexer.lanes import (
    lane_for_root,
    lane_root,
    websearch_policy,
)
from ai_librarian.indexer.parse_stage import ParseStage
from ai_librarian.indexer.run_state import RunState
from ai_librarian.indexer.sources import SESSION_CACHE_DIRNAME
from ai_librarian.indexer.stats import build_run_stats
from ai_librarian.indexer.summarize import SummarizeStage
from ai_librarian.indexer.usage import aggregate_usage
from ai_librarian.indexer.websearch_stage import WebSearchStage
from ai_librarian.models import disambiguate_overloads

# Importing the adapter modules performs their `register_adapter`
# side effect; `get_adapter` dispatch stays empty without this.
from ai_librarian.parsing import (
    cpp_adapter,  # noqa: F401
    python_adapter,  # noqa: F401
)
from ai_librarian.parsing.base import (
    adapter_for_language,
    languages,
)

__all__ = [
    "IndexPipeline",
]

_LOG = logging.getLogger(__name__)


class IndexPipeline:
  """Drive one package through parse → gate → graph → summarize → GC."""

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
               parse_pool=None):
    self._parse_idle_timeout_s = float(parse_idle_timeout_s)
    #: Optional shared ParseWorkerPool. Concurrency-safe by design:
    #: each leased child serves one request at a time on its own pipe,
    #: so concurrent callers (parallel wave threads) never share one.
    self._parse_pool = parse_pool
    self._store = store
    self._gateway = gateway
    self._package = package
    self._workspace = workspace
    self._clang_session = clang_session
    self._max_summary_chars = int(max_summary_chars)
    self._max_context_lines = max(1, int(max_context_lines))
    self._max_workers = max(1, int(max_workers))
    #: Extra worker rounds over still-deferred items whose dependencies
    #: completed during the run; heals transient LLM failures in-run.
    self._deferred_retry_rounds = max(0, int(deferred_retry_rounds))
    self._source_lookup_paths = list(source_lookup_paths or ())
    self._websearch_config = websearch_config
    self._web_searcher = web_searcher
    self._fetch_url_fn = fetch_url_fn
    #: compile_commands.json resolution, resolved once per run,
    #: lazily on first C++ parse.
    self._compile_commands = compile_commands
    self._compile_db_timeout_s = compile_db_timeout_s
    self._compile_db_max_groups = compile_db_max_groups
    #: Item-level deferral ledger (repair-pass bookkeeping). Key is the
    #: tuple of the item's member ids, value carries reason ("llm",
    #: "embed" or "cascade:<member>"), attempts and the last error.
    #: Seeded from the persisted side record, pruned by GC, persisted
    #: back at run end so the next run repairs only what failed.
    #: The map itself and its lock live on the ledger object.
    self._deferred = DeferredLedger(store, package.package_id)
    #: AST persistence dir for the session; colocated with the index
    #: store so a non-`:memory:` sqlite backend reuses its directory.
    self._session_cache_dir = (os.path.join(
        os.path.dirname(
            os.path.realpath(store.path)), SESSION_CACHE_DIRNAME) if getattr(
                store, "path", None) not in (None, "", ":memory:") else None)
    # Stages are constructed once, with their collaborators named
    # explicitly: each constructor is the stage's whole contract, so a
    # wiring mistake is a TypeError here instead of an AttributeError
    # halfway through a run.
    self._parse_stage = ParseStage(package,
                                   workspace,
                                   store,
                                   clang_session=clang_session,
                                   parse_pool=parse_pool,
                                   session_cache_dir=self._session_cache_dir,
                                   compile_commands=compile_commands,
                                   compile_db_timeout_s=compile_db_timeout_s,
                                   compile_db_max_groups=compile_db_max_groups,
                                   parse_idle_timeout_s=parse_idle_timeout_s)
    self._websearch_stage = WebSearchStage(package,
                                           store,
                                           gateway,
                                           websearch_config=websearch_config,
                                           web_searcher=web_searcher,
                                           fetch_url_fn=fetch_url_fn)
    self._summarize_stage = SummarizeStage(package,
                                           store,
                                           gateway,
                                           self._deferred,
                                           max_workers=max_workers,
                                           deferred_retry_rounds=deferred_retry_rounds,
                                           max_summary_chars=max_summary_chars,
                                           max_context_lines=max_context_lines)

  def run(self):
    """Index the package; returns a stats dict for logging/tests.

    Seven-stage pipeline, each stage feeds the next.

    Data flow between stages (what each produces/consumes):

      Stage   Method               Input                    Output
      -----   ------               ------                   ------
      1       _parse_stage()       source files on disk     dict[str, ParseResult]
                                                 keyed by relative path (posix sep)
      2       _gate_stage()        ParseResult dict         ImportGate mapping
                                                 raw_import -> (verdict, target)
                                                 verdict: INTERNAL/KNOWN/EXTERNAL/
                                                 EXTERNAL_UNRESOLVABLE
      3       WebSearchStage(self).run() gate's EXTERNAL list websearch_findings dict
                                                 pkg:{id}:websearch_findings
      4       _graph_stage()       ParseResult dict         SymbolGraph (nodes+edges)
      5       _summarize_stage()   graph + parse results   summaries per symbol
      6       GC                   deferred ledger          pruned deferred items
      7       persist              summaries + symbols      KV + FTS + vec rows

    Stage 2 raises MissingDependenciesError if any externals are
    resolvable (must index providers first). Stage 3 degrades on
    network failure (warned skip, never fatal). Stages 4-7 are atomic
    within the store transaction.

    Stage 1: parse — C++ uses single clang-session covering pass
    (one libclang TU per file, memoized toolchain probe) and hard
    requires libclang-ng: a package without the session fails loudly
    (install the indexer extra). Other languages use per-file adapter
    parse. Failures are logged + skipped, never crash (skip+warn+tally).

    Stage 2: import gate — classify every import root:
    INTERNAL (package-internal module or already-indexed package),
    KNOWN (ecosystem registry, Python stdlib, or C++ language headers),
    EXTERNAL (needs provider indexing or websearch). EXTERNAL roots
    get queued for auto-index discovery.

    Stage 3: websearch — resolve EXTERNAL roots via web search.
    Only when websearch policy != "never". Lane decisions + findings
    persisted per import root.

    Stage 4: graph — build dependency edges between symbols
    (calls, imports) plus dependency tree hash for change detection.

    Stage 5: summarize — LLM summarize per symbol (gateway,
    rate-limited, model stack). Deferred ledger: symbols that fail
    keep structural records. Embedding per symbol (gateway embed)
    -> vec0 row.

    Stage 6: GC — remove symbols no longer present (source deleted/
    renamed). KV + FTS + vec rows deleted together.

    Stage 7: persist bookkeeping:
      * upsert_package() -> packages table row
      * set("symbol", pkg:...:imports) -> import verdicts
        (auto-index reads these without re-parsing; `pkg:` prefix
        excludes from GC). Keys are the raw import strings; values
        are [verdict, target] lists like ["EXTERNAL", "numpy"].
      * set("symbol", pkg:...:dep_tree_hash) -> change detection
      * _persist_deferred() -> deferred symbol ledger (empty = delete)
      * set_completed(...) -> completion marker

    All symbol writes (steps 5-7) happen inside SQLite transactions
    so no symbol is half-searchable if the process dies mid-write.
    """
    # Fresh per-run state: tallies, findings, and caches reset here so
    # re-running a pipeline instance cannot inherit the last run's
    # lanes/ledgers. It is a run local — never stored on self — and is
    # handed to each stage explicitly.
    state = RunState()
    # Stage 1: parse. Fills the parse-owned state fields, including the
    # system-include probe result the gate reads as a plain value.
    parse_results = self._parse_stage.run(state)
    # Stage 2: import gate — classify every import root
    gate = self._gate_stage(parse_results, state)
    # Stage 3: websearch lane for unresolvable externals. The side
    # record seeds only bare-root fallback digests: per-API digests
    # live in the global TTL cache and are re-read there every run, so
    # an expired per-API record can never resurrect through the
    # per-package snapshot.
    state.websearch_findings = {
        key: digest for key, digest in (self._store.get(
            "symbol", f"pkg:{self._package.package_id}:websearch_findings") or {}
                                       ).items() if "|" not in key
    }
    self._websearch_stage.run(state)
    # Stage 4: build symbol graph (overloads disambiguated package-wide)
    graph = self._graph_stage(parse_results)
    # Stage 5: summarize symbols in topological order
    stats = self._summarize_stage.run(state, parse_results, graph)
    # Stage 6: GC prune — remove stale symbols (source deleted/renamed)
    removed = self._gc_stage(graph)
    # Stage 7: persist bookkeeping
    self._store.upsert_package(self._package)
    dep_tree_hash = graph.dependency_tree_hash()
    self._store.set("symbol", f"pkg:{self._package.package_id}:dep_tree_hash",
                    {"hash": dep_tree_hash})
    # Package-level import verdicts: the CLI's auto-index reads these
    # to discover recursive indexing targets without re-parsing. Keys
    # are the raw import strings; bookkeeping records are excluded
    # from GC by the `pkg:` prefix. Persisted *before* the completion
    # marker so a crashed run's partial verdicts survive for retries.
    self._store.set("symbol", f"pkg:{self._package.package_id}:imports", {
        raw: list(verdict) for raw, verdict in gate.mapping.items()
    })
    # Deferred-ledger bookkeeping: persist what failed this run so the
    # next one repairs it (empty ledger deletes the previous record).
    self._deferred.persist()
    self._store.set_completed(
        f"package:{self._package.package_id}:{self._package.version}")
    return build_run_stats(state, self._deferred, stats, removed, dep_tree_hash,
                           gate.mapping, self._package.package_id)

  def _gate_stage(self, parse_results, state):
    indexed_names = []
    for record in self._store.scan("package"):
      name = record.get("root_folder_name") or ""
      if name:
        indexed_names.append(name)
    package = self._package
    gate = ImportGate(
        indexed_names,
        system_include_dirs=state.system_include_dirs,
        local_modules=ImportGate.local_view(parse_results, package),
    )
    externals = []
    unresolvables = []
    adapters = {language: adapter_for_language(language) for language in languages()}
    for rel, result in sorted(parse_results.items()):
      imports = result.module_imports
      # Iterate the emitting adapter's declared groups, not per-language
      # field names: a new language plugs in by declaring its groups and
      # hooks — this stage never learns a new field name.
      for language, adapter_cls in adapters.items():
        if language != package.language:
          continue
        for group in adapter_cls.IMPORT_GROUPS:
          for raw in imports.imports.get(group, ()):
            verdict = gate.classify(raw, language)
            if verdict[0] != IMPORT_EXTERNAL:
              continue
            # File-relative import grammars (C++ quoted includes
            # resolve against the including file's directory first)
            # are invisible to the workspace-root anchor ladder: the
            # same spelling can resolve from one directory and not
            # another. Resolution is per including file, so it must
            # bypass the classify cache; a hit re-keys the verdict
            # under the resolved path's anchor. First resolution
            # wins for a spelling included from several directories.
            resolved = adapter_cls.resolve_file_relative(raw, rel)
            # File-relative resolution only counts when the resolved
            # path is actually a parsed file in this package — a bare
            # spelling of a truly missing header must still surface
            # as EXTERNAL.
            if resolved is not None and resolved in parse_results:
              gate.mapping[f"{language}:{raw}"] = (
                  IMPORT_INTERNAL,
                  None,
              )
              continue
            if any(
                resolve_external_source(root, self._source_lookup_paths) is None
                for root in adapter_cls.import_roots(raw)):
              # No local source anywhere under the lookup paths: a
              # distinct verdict so the CLI's discovery pass
              # (EXTERNAL-only) skips it. The lane decision (reindex vs
              # websearch vs fail) is the gate stage's job, driven by
              # policy — never a guess.
              gate.mapping[f"{language}:{raw}"] = (
                  IMPORT_EXTERNAL_UNRESOLVABLE,
                  raw,
              )
              unresolvables.append((rel, raw))
            else:
              externals.append((rel, raw))
    if externals or unresolvables:
      # Verdicts are persisted even on the failure path: the CLI's
      # auto-index reads them to discover which providers to index
      # before retrying this package. EXTERNAL_UNRESOLVABLE entries are
      # persisted too — the websearch lane reads them on the retry.
      self._store.set("symbol", f"pkg:{package.package_id}:imports", {
          raw: list(verdict) for raw, verdict in gate.mapping.items()
      })
    if externals:
      # Resolvable externals always fail first (deps-first invariant):
      # their providers must be indexed before this consumer. Under
      # policy=fallback, packages whose externals are ALL unresolvable
      # may proceed through the websearch lane.
      raise MissingDependenciesError(
          f"Unresolved external dependencies in {package.package_id}: "
          f"{externals} — index the providing packages first or extend the "
          "known-ecosystem registry")
    # C++ attribution: usage surface is computed AFTER the gate
    # verdicts exist, because declaration evidence resolves through the
    # reverse include index (declared file -> lane root of the spelling
    # that pulled it in). Pure-Python runs compute the same surface as
    # before (no declared files exist). The index is built purely from
    # parse evidence — the session's resolve events joined with the
    # gate's external/unresolvable verdict map (keys are
    # ``{language}:{raw}``; the gate classified every external, so its
    # raw spelling -> lane root covers the spellings the session
    # resolved).
    spelling_roots = {}
    if package.language == "cpp":
      for key, verdict in gate.mapping.items():
        _lang, sep, raw = key.partition(":")
        if sep and verdict[0] in (IMPORT_EXTERNAL, IMPORT_EXTERNAL_UNRESOLVABLE):
          spelling_roots[raw] = lane_root(raw, package.language)
    state.declared_roots_by_file = build_reverse_index(state.resolve_events or (),
                                                       spelling_roots)
    declared_root_for_file = (state.declared_roots_by_file.get
                              if state.declared_roots_by_file else None)
    state.usage = aggregate_usage(parse_results, declared_root_for_file)
    # Deliberately spelling-path-aware: an edge counts as declared when
    # it carries evidence; it counts as attributed when the declaration
    # resolved through the index AND the edge took the declaration path
    # (a package-internal declaration drops, not spelling-falls-back).
    state.cpp_declared_edges = 0
    state.cpp_attributed_calls = 0
    for result in parse_results.values():
      for symbol in result.symbols:
        for edge in symbol.calls or ():
          if edge.declared_file is None:
            continue
          state.cpp_declared_edges += 1
          if declared_root_for_file is not None and (state.declared_roots_by_file.get(
              edge.declared_file) is not None):
            state.cpp_attributed_calls += 1
    if unresolvables:
      policy = websearch_policy(self._websearch_config)
      if policy == "never":
        raise MissingDependenciesError(
            f"Unresolvable external dependencies in {package.package_id} "
            f"(no local source, websearch policy=never): {unresolvables} "
            "— index the providing packages first")
      # policy=fallback: proceed into the websearch lane. Every
      # unresolvable root is lane "websearch"; the usage surface (pure
      # AST join, already done) decides inside the stage whether the
      # root goes per-API (attributed APIs exist) or to the zero-API
      # root-level fallback.
      lanes = {}
      for _rel, raw in unresolvables:
        root = lane_root(raw, package.language)
        lanes[root] = lane_for_root(self._websearch_config, root)
      state.websearch_lanes = lanes
    return gate

  def _graph_stage(self, parse_results):
    graph = SymbolGraph()
    # Overload collisions (same qualified_name, same bare id) must be
    # split before graph build: downstream validation rejects
    # duplicate ids with different content, and everything after
    # this point (summaries, edges, persisted records) reads
    # graph.symbols. The bare id survives on the primary overload,
    # so statically resolved call edges stay correct.
    #
    # Disambiguation is package-wide, not per-file: C++ headers split
    # one logical entity across files (declaration in x.h, definition
    # in y.h share a qualified name), which per-file numbering would
    # leave as duplicate ids. Python is unaffected — module-prefixed
    # qualified names never collide across files.
    all_symbols = []
    for result in parse_results.values():
      all_symbols.extend(result.symbols)
    graph.add_symbols(disambiguate_overloads(all_symbols))
    return graph

  def _gc_stage(self, graph):
    # GC's live set must be the *persisted* id set: the graph carries the
    # post-disambiguation ids (overload secondaries gained suffixes), so
    # deriving it from raw parse results would delete fresh records.
    current = set(graph.symbols)
    removed = 0
    for record in list(self._store.scan("symbol")):
      # Only real symbol records carry package_id; bookkeeping records
      # (index:*, pkg:*:dep_tree_hash) do not and are skipped by this.
      if record.get("package_id") != self._package.package_id:
        continue
      symbol_id = record.get("symbol_id")
      if symbol_id and symbol_id not in current:
        self._store.delete_symbol(symbol_id)
        self._store.delete("symbol", f"index:{symbol_id}")
        removed += 1
    # Deferred marks for symbols that vanished from the graph are
    # stale bookkeeping; drop them so the side record stays truthful.
    self._deferred.prune(current)
    return removed
