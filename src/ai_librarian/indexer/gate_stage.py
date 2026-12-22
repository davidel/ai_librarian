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
from ai_librarian.indexer.include_index import (
    build_reverse_index,
    include_dirs_from_flags,
)
from ai_librarian.indexer.lanes import (
    lane_for_root,
    lane_root,
    verdict_key,
    websearch_policy,
)
from ai_librarian.indexer.usage import aggregate_usage
from ai_librarian.parsing.language_registry import adapter_for_language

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
               adapters=None,
               workspace=None):
    self._store = store
    self._package = package
    self._source_lookup_paths = list(source_lookup_paths or ())
    self._websearch_config = websearch_config
    #: Per-package adapter instances ({language: adapter}) carrying
    #: the package's import roots; the gate's local view is phrased
    #: through them so verdicts match the parse's minted names.
    self._adapters = dict(adapters or {})
    #: Workspace root the parse rel paths are relative to; build
    #: evidence include dirs are contained against it.
    self._workspace = workspace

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
    (adapters, include_dirs_by_file, fallback_include_dirs, basename_index,
     suffix_index, learned_roots, clang_seen, clang_internal, clang_resolved,
     clang_diagnosed) = self._evidence_indexes(state, parse_results)
    ambiguous = []
    eliminated = []
    for rel, result in sorted(parse_results.items()):
      imports = result.module_imports
      for language, adapter_cls in adapters.items():
        for group in adapter_cls.IMPORT_GROUPS:
          for raw in imports.imports.get(group, ()):
            verdict = gate.classify(raw, language)
            if verdict[0] != IMPORT_EXTERNAL:
              continue
            # File-relative ladder (adapter-owned, instance-phrased):
            # a candidate that parses in this run is intra-package
            # wiring, not an external dependency. The adapter answers
            # the ordered candidates; the gate owns existence against
            # parse_results. Generic code never guesses basenames —
            # any unique-basename rescue is the adapter's last rung,
            # scoped to its own language.
            evidence_dirs = include_dirs_by_file.get(rel, fallback_include_dirs)
            instance = self._adapters.get(language)
            if instance is not None:
              candidates = instance.include_candidates(raw,
                                                       rel,
                                                       include_dirs=evidence_dirs)
            else:
              resolved = adapter_cls.resolve_file_relative(raw, rel)
              candidates = (resolved,) if resolved else ()
            # Clang backstop: a spelling the session resolved inside
            # the package is INTERNAL even if structural evidence
            # disagrees.
            if raw in clang_internal.get(
                rel, ()) or (raw.startswith("<") and
                             raw[1:-1] in clang_internal.get(rel, ())):
              candidates = candidates + (rel,)
              gate.mapping[verdict_key(language, raw)] = (
                  IMPORT_INTERNAL,
                  None,
              )
              continue
            if any(path in parse_results for path in candidates):
              gate.mapping[verdict_key(language, raw)] = (
                  IMPORT_INTERNAL,
                  None,
              )
              continue
            # Unique in-tree suffix rung (adapter-scoped by the
            # candidates seam's language, multi-segment bracket
            # spellings only): exactly one in-tree home resolves;
            # the discovered prefix is learned as a run-scoped
            # root for later spellings. Ambiguity never guesses.
            if raw.startswith("<") and raw.endswith(">") and "/" in raw:
              body = raw[1:-1]
              if ".." not in body.split("/"):
                found = None
                for root_prefix in learned_roots.get(language, ()):
                  probe = f"{root_prefix}/{body}" if root_prefix else body
                  if probe in parse_results:
                    found = probe
                    break
                if found is None:
                  matches = suffix_index.get(body, [])
                  if len(matches) == 1:
                    found = matches[0]
                    prefix = found[:-(len(body) + 1)] if len(found) > len(body) else ""
                    learned = learned_roots.setdefault(language, [])
                    if prefix not in learned:
                      learned.append(prefix)
                if found is not None:
                  gate.mapping[verdict_key(language, raw)] = (
                      IMPORT_INTERNAL,
                      None,
                  )
                  continue
            # Ambiguous in-tree tolerance: under a manifest-declared
            # scope, a spelling with several homes in the full tree
            # (scope fallback set) singles out none — the homes sit
            # outside the declaration. Recorded, never guessed,
            # never fatal; the includer's own declarations still
            # index. Under fallback scope (no declaration) ambiguity
            # stays an ordinary unresolvable external.
            base = raw.strip("<>\"")
            if "/" not in base and "\\" not in base:
              homes = basename_index.get(base, ())
              if (len(homes) > 1 and state.parse.scope_source == "manifest"):
                ambiguous.append((rel, raw))
                continue
            # Clang-eliminated tolerance: a spelling the session
            # only inferred from text (never diagnosed unresolved,
            # never resolved) was eliminated by preprocessing
            # (dead branch) — clang would have diagnosed a live
            # miss. Recorded, never fatal.
            if rel in clang_seen and raw not in clang_diagnosed.get(rel, ()) \
                and raw not in clang_resolved.get(rel, ()):
              eliminated.append((rel, raw))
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
    return self._finish(state, gate, parse_results, externals, unresolvables,
                        eliminated, ambiguous)

  def _evidence_indexes(self, state, parse_results):
    """Build the read-only evidence indexes the classify loop consults.

    Returns plain dicts/tuples: per-language adapter classes,
    build-evidence include dirs (specific + fallback), the basename
    and suffix indexes, the learned-root table the loop mutates,
    and the four clang-authority indexes. No run state is written.
    """
    package = self._package
    # Every participating language classifies its own import groups;
    # the verdict ladder and lane keys are already language-tagged.
    adapters = {}
    for language in package.languages:
      adapter_cls = adapter_for_language(language)
      if adapter_cls is not None:
        adapters[language] = adapter_cls
    # Build-evidence include dirs, per including file: the flag
    # group that names the file wins, the fallback group (empty
    # files tuple) covers the rest — the session's own matching.
    # Dirs are made workspace-relative and contained; evidence
    # pointing outside the package is external by definition.
    include_dirs_by_file = {}
    fallback_include_dirs = ()
    workspace_root = None
    if self._workspace:
      workspace_root = os.path.realpath(self._workspace)
    elif self._adapters:
      for instance in self._adapters.values():
        root = getattr(instance, "package_root", None)
        if root:
          workspace_root = os.path.realpath(root)
          break
    if state.parse.flag_groups:
      specific = {}
      for flags, files in state.parse.flag_groups:
        dirs = []
        for directory in include_dirs_from_flags(flags):
          if workspace_root is None:
            rel_dir = directory.replace(os.sep, "/").strip("/")
          else:
            target = directory
            if not os.path.isabs(target):
              target = os.path.join(workspace_root, target)
            rel_dir = os.path.relpath(os.path.realpath(target),
                                      workspace_root).replace(os.sep, "/")
            if rel_dir == ".." or rel_dir.startswith("../"):
              continue
          if rel_dir not in dirs:
            dirs.append(rel_dir)
        if files:
          for rel_file in files:
            specific[rel_file] = tuple(dirs)
        else:
          fallback_include_dirs = tuple(dirs)
      include_dirs_by_file = specific
    # Basename index over the full tree (scope fallback set): how
    # many homes a bare spelling has, for the ambiguous rung.
    basename_index = {}
    for rel_path in state.parse.scope_fallback_files:
      basename_index.setdefault(os.path.basename(rel_path), []).append(rel_path)
    # In-tree suffix index for the unique-path rung: suffix -> rels.
    suffix_index = {}
    for rel_path in parse_results:
      parts = rel_path.split("/")
      for index in range(len(parts)):
        suffix_index.setdefault("/".join(parts[index:]), []).append(rel_path)
    learned_roots = {}  # language -> [workspace-relative prefixes]
    clang = self._clang_indexes(state, workspace_root)
    return (adapters, include_dirs_by_file, fallback_include_dirs, basename_index,
            suffix_index, learned_roots) + clang

  def _clang_indexes(self, state, workspace_root):
    """The four clang-authority indexes from session resolve events.

    Includer -> spellings the session saw (any outcome), spellings
    it diagnosed, spellings it resolved, and spellings resolved
    inside the package. Empty when the session covered nothing.
    """
    # Clang authority: includer -> spellings the session saw (any
    # outcome), and spellings resolved inside the package.
    clang_seen = {}
    clang_internal = {}
    clang_resolved = {}
    clang_diagnosed = {}
    session_authoritative = bool(state.parse.session_files_covered)
    for event in state.parse.resolve_events or ():
      if not session_authoritative:
        break
      if not event.spelling or not event.includer:
        continue
      spelling = event.spelling
      # Diagnostics carry bare spellings; the structural scan emits
      # bracketed system and bare local forms. Index the body under
      # both keys so either form matches.
      clang_seen.setdefault(event.includer, set()).add(spelling)
      if getattr(event, "diagnosed", False):
        clang_diagnosed.setdefault(event.includer, set()).add(spelling)
      if spelling.startswith("<") and spelling.endswith(">"):
        clang_seen[event.includer].add(spelling[1:-1])
      elif spelling.startswith('"') and spelling.endswith('"'):
        clang_seen[event.includer].add(spelling[1:-1])
      if event.resolved_path:
        clang_resolved.setdefault(event.includer, set()).add(spelling)
        try:
          rel_target = os.path.relpath(
              os.path.realpath(event.resolved_path), workspace_root).replace(
                  os.sep, "/") if workspace_root else None
        except ValueError:
          rel_target = None
        if rel_target and not rel_target.startswith("../"):
          internal_set = clang_internal.setdefault(event.includer, set())
          internal_set.add(event.spelling)
          if (event.spelling.startswith("<") and event.spelling.endswith(">")):
            internal_set.add(event.spelling[1:-1])
    return clang_seen, clang_internal, clang_resolved, clang_diagnosed

  def _finish(self, state, gate, parse_results, externals, unresolvables, eliminated,
              ambiguous):
    """Publish gate results, persist verdicts, raise or set lanes.

    Runs after the classify loop. Verdicts are persisted even on
    the failure path (the CLI's auto-index reads them), then
    resolvable externals raise, attribution/usage is computed,
    and unresolvables either raise or become websearch lanes.
    """
    package = self._package
    state.gate.eliminated_includes = eliminated
    state.gate.ambiguous_includes = ambiguous
    if externals or unresolvables:
      # Verdicts are persisted even on the failure path: the CLI's
      # auto-index reads them to discover which providers to index
      # before retrying this package. EXTERNAL_UNRESOLVABLE entries are
      # persisted too — the websearch lane reads them on the retry.
      self._store.set("symbol", self._store.imports_key(package.package_id), {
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
