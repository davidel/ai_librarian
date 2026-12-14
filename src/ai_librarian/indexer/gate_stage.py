"""The import gate stage: classify imports, set websearch lanes, compute usage.

Owns the import-classify loop formerly living in IndexPipeline._gate_stage.
"""

import logging
import os

from ai_librarian.indexer.errors import MissingDependenciesError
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
    verdict_key,
    websearch_policy,
)
from ai_librarian.indexer.usage import aggregate_usage
from ai_librarian.parsing.base import adapter_for_language

_LOG = logging.getLogger(__name__)


class GateStage:
  """Classify every import root, persist verdicts, set websearch lanes.

  Inputs: parse results + store-scanned indexed package names.
  Outputs: an ImportGate (raw_import -> (verdict, target)) plus
  run-state fields consumed by later stages:
    declared_roots_by_file, usage, declared_edges,
    attributed_calls, websearch_lanes.
  """

  def __init__(self,
               store,
               package,
               source_lookup_paths=(),
               websearch_config=None,
               adapters=None):
    self._store = store
    self._package = package
    self._source_lookup_paths = list(source_lookup_paths or ())
    self._websearch_config = websearch_config
    #: Per-package adapter instances ({language: adapter}) carrying
    #: the package's import roots; the gate's local view is phrased
    #: through them so verdicts match the parse's minted names.
    self._adapters = dict(adapters or {})

  def run(self, state, parse_results):
    """Run the import gate stage.

    Args:
      state: RunState (mutated: declared_roots_by_file, usage,
          declared_edges, attributed_calls, websearch_lanes).
      parse_results: dict[str, ParseResult] keyed by relative path.

    Returns:
      ImportGate: the gate with its mapping populated.

    Raises:
      MissingDependenciesError: if resolvable externals exist, or
          unresolvable externals exist with websearch policy=never.
    """
    package = self._package
    indexed_names = []
    for record in self._store.scan("package"):
      name = record.get("root_folder_name") or ""
      if name:
        indexed_names.append(name)
    gate = ImportGate(
        indexed_names,
        system_include_dirs=state.parse.system_include_dirs,
        local_modules=ImportGate.local_view(parse_results,
                                            package,
                                            adapters=self._adapters),
        adapters=self._adapters,
    )
    externals = []
    unresolvables = []
    # Every participating language classifies its own import groups;
    # the verdict ladder and lane keys are already language-tagged.
    adapters = {}
    for language in package.languages:
      adapter_cls = adapter_for_language(language)
      if adapter_cls is not None:
        adapters[language] = adapter_cls
    for rel, result in sorted(parse_results.items()):
      imports = result.module_imports
      for language, adapter_cls in adapters.items():
        for group in adapter_cls.IMPORT_GROUPS:
          for raw in imports.imports.get(group, ()):
            verdict = gate.classify(raw, language)
            if verdict[0] != IMPORT_EXTERNAL:
              continue
            # File-relative rescue: a sibling module that parses in this
            # run is intra-package wiring, not an external dependency.
            resolved = adapter_cls.resolve_file_relative(raw, rel)
            if resolved is not None and resolved in parse_results:
              gate.mapping[verdict_key(language, raw)] = (
                  IMPORT_INTERNAL,
                  None,
              )
              continue
            # TEMPORARY (see docs/PROPER_MODULE_NAMESPACING.md): a bare
            # include spelling may name a file elsewhere in the tree
            # (SV `include search paths / filelists routinely do).
            # When exactly one parsed file carries that basename, the
            # spelling is intra-package wiring too; ambiguity stays
            # external. The proper fix is adapter-owned include-root
            # detection — this fallback only stops the gate from
            # refusing a package whose includes are all in-tree.
            if "/" not in raw and "\\" not in raw:
              matches = [
                  path for path in parse_results if os.path.basename(path) == raw
              ]
              if len(matches) == 1:
                gate.mapping[verdict_key(language, raw)] = (
                    IMPORT_INTERNAL,
                    None,
                )
                continue
            # Probe configured lookup paths for the importable source.
            roots = adapter_cls.import_roots(raw)
            if any(
                resolve_external_source(root, self._source_lookup_paths) is None
                for root in roots):
              gate.mapping[verdict_key(language, raw)] = (
                  IMPORT_EXTERNAL_UNRESOLVABLE,
                  raw,
              )
              unresolvables.append((rel, raw, language))
            else:
              externals.append((rel, raw, language))
    if externals or unresolvables:
      # Verdicts are persisted even on the failure path: the CLI's
      # auto-index reads them to discover which providers to index
      # before retrying this package. EXTERNAL_UNRESOLVABLE entries are
      # persisted too — the websearch lane reads them on the retry.
      self._store.set("symbol", f"pkg:{package.package_id}:imports", {
          raw: list(verdict) for raw, verdict in gate.mapping.items()
      })
    if externals:
      raise MissingDependenciesError(
          f"Unresolved external dependencies in {package.package_id}: "
          f"{externals} — index the providing packages first or extend the "
          "known-ecosystem registry")
    # Declaration attribution: usage surface computed after gate
    # verdicts exist, because declaration evidence resolves through
    # the reverse include index (declared file -> lane root of the
    # spelling that pulled it in). Only languages whose backend
    # emits declared files participate; other runs compute the same
    # surface as before (no declared files exist) — excluding them
    # keeps their import spellings out of the reverse index, where a
    # same-named header could otherwise steal the attribution.
    attributing = set()
    for language in package.languages:
      adapter_cls = adapter_for_language(language)
      if (adapter_cls is not None and adapter_cls.DECLARED_FILE_ATTRIBUTION):
        attributing.add(language)
    spelling_roots = {}
    for key, verdict in gate.mapping.items():
      # Bare Python verdict keys carry no ":" separator and are
      # skipped by the partition check, as before.
      lang, sep, raw = key.partition(":")
      if (sep and lang in attributing and
          verdict[0] in (IMPORT_EXTERNAL, IMPORT_EXTERNAL_UNRESOLVABLE)):
        spelling_roots[raw] = lane_root(raw, lang)
    state.gate.declared_roots_by_file = build_reverse_index(
        state.parse.resolve_events or (), spelling_roots)
    declared_root_for_file = (state.gate.declared_roots_by_file.get
                              if state.gate.declared_roots_by_file else None)
    state.gate.usage = aggregate_usage(parse_results,
                                       declared_root_for_file,
                                       package_id=package.package_id)
    state.gate.declared_edges = 0
    state.gate.attributed_calls = 0
    for result in parse_results.values():
      for symbol in result.symbols:
        for edge in symbol.calls or ():
          if edge.declared_file is None:
            continue
          state.gate.declared_edges += 1
          if (declared_root_for_file is not None and
              state.gate.declared_roots_by_file.get(edge.declared_file) is not None):
            state.gate.attributed_calls += 1
    if unresolvables:
      policy = websearch_policy(self._websearch_config)
      if policy == "never":
        raise MissingDependenciesError(
            f"Unresolvable external dependencies in {package.package_id} "
            f"(no local source, websearch policy=never): {unresolvables} "
            "— index the providing packages first")
      lanes = {}
      for _rel, raw, language in unresolvables:
        root = lane_root(raw, language)
        lanes[root] = lane_for_root(self._websearch_config, root)
      state.gate.websearch_lanes = lanes
    return gate
