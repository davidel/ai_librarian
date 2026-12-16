"""The parse stage: isolated parse execution for one package.

Owns the session wiring (clang and slang backends, dispatched per
language), the per-file rescue ladder, and the compile_commands.json
flag resolution. The parent process never loads libclang or pyslang;
parses run in a freshly spawned child (see parsing/executor.py).
"""

import hashlib
import importlib.util
import logging
import os

from ai_librarian.indexer.errors import IndexingError
from ai_librarian.indexer.include_index import include_dirs_from_flags
from ai_librarian.indexer.source_loader import STORED_MANIFEST_PATHS
from ai_librarian.indexer.sources import file_stamp, walk_source_files
from ai_librarian.models import ModuleImports
from ai_librarian.parsing.adapters import ensure_adapters_registered
from ai_librarian.parsing.base import ParseResult, adapter_for_language, get_adapter
from ai_librarian.parsing.cpp.compile_db import (
    DEFAULT_GENERATE_TIMEOUT_S,
    DEFAULT_MAX_GROUPS,
    build_flag_groups,
    resolve_flag_source,
)
from ai_librarian.parsing.executor import ParseExecutor
from ai_librarian.parsing.proto import ParseRequest

_LOG = logging.getLogger(__name__)


def _session_backend_of(adapter_cls):
  """Routing backend for one adapter class: ``"clang"`` or ``"slang"``.

  Session-backed adapters declare their backend module
  (``SESSION_MODULE``); the clang adapter's label (``libclang-ng``)
  maps to the ``"clang"`` route, everything declaring a ``pyslang``
  module routes to ``"slang"``. Adapters without a module
  declaration keep the historical clang route.
  """
  if adapter_cls is None:
    return "clang"
  module = getattr(adapter_cls, "SESSION_MODULE", None)
  if module == "pyslang":
    return "slang"
  return "clang"


def _slang_available(adapter_cls):
  """Whether the slang backend module is importable (never imported here).

  The parent process must never load pyslang (isolation rule); the
  probe is an availability check only — the parse child imports it.
  """
  module = getattr(adapter_cls, "SESSION_MODULE", None) or "pyslang"
  try:
    return importlib.util.find_spec(module) is not None
  except (ImportError, ValueError):
    return False


def _session_capable(stage, adapter_cls):
  """Whether one session language's backend capability is present."""
  if adapter_cls is None or not adapter_cls.REQUIRES_SESSION_PARSE:
    return True
  if _session_backend_of(adapter_cls) == "slang":
    return _slang_available(adapter_cls)
  return stage._clang_session is not None


def _sv_manifest_order(stage, adapter_cls):
  """Manifest-ordered SV file list (Q1); () when no filelist declares.

  Falls back to the walk order in `_session_parse_for` when the
  adapter declares nothing usable.
  """
  adapter = stage.adapters().get(adapter_cls.LANGUAGE_NAME)
  if adapter is None:
    return ()
  declared = adapter.declared_source_files(stage._manifests)
  return tuple(declared) if declared else ()


def _order_sv_files(files, sv_order):
  """Manifest-ordered subset of `files` (Q1), walk order for the rest."""
  if not sv_order:
    return files
  rank = {rel: i for i, rel in enumerate(sv_order)}
  return sorted(files, key=lambda rel: (rank.get(rel, len(rank)), rel))


def _merge_outcomes(outcomes):
  """Merge per-backend outcomes into one ParseOutcome (mixed packages).

  Symbols/imports/events/roots are concatenated in pass order;
  ``tus_parsed``/``files_covered`` sum; ``parse_time_s`` sums; the
  merged backend label joins the per-pass labels. The single-pass
  case never reaches here (returned verbatim by `_session_parse`).
  """
  from ai_librarian.parsing.proto import ParseOutcome

  symbols = []
  events = []
  imports = {}
  parse_time_s = 0.0
  tus = 0
  covered = 0
  labels = []
  for outcome in outcomes:
    symbols.extend(outcome.symbols)
    events.extend(outcome.resolve_events)
    for rel, raws in (outcome.imports_by_file or {}).items():
      imports.setdefault(rel, set()).update(raws)
    parse_time_s += outcome.parse_time_s or 0.0
    tus += outcome.tus_parsed or 0
    covered += outcome.files_covered or 0
    labels.append(outcome.backend or "")
  return ParseOutcome(
      symbols=tuple(symbols),
      resolve_events=tuple(events),
      imports_by_file={
          rel: sorted(raws) for rel, raws in imports.items()
      },
      parse_time_s=parse_time_s,
      backend="+".join(label for label in labels if label) or "session",
      tus_parsed=tus,
      files_covered=covered,
  )


class ParseStage:
  """Walks the workspace and parses every dispatchable file.

  Args:
    package: the package record being indexed.
    workspace: absolute package root.
    store: index store (per-file stamps are written here).
    clang_session: the clang session, or None. Stays the C++
      capability flag and the system-include probe source; the parse
      itself is delegated to a child process.
    parse_pool: optional shared ParseWorkerPool.
    session_cache_dir: AST persistence dir for the child, or None.
    compile_commands: compile_commands.json mode ("auto"/"off"/path).
    compile_db_timeout_s: generation timeout for a discovered DB.
    compile_db_max_groups: cap on generated flag groups.
    parse_idle_timeout_s: child idle watchdog.
    env_include_dirs: environment-folder header directories
      (layer B.4.2); appended as ``-isystem`` to every session argv
      and published into the gate's system-include set.
    env_cmake_env: environment mapping for the CMake configure
      subprocess (the configure-env lever: FetchContent source dirs
      + stub-config prefix from `parsing.cmake_env`); empty/None
      leaves generation env-neutral.
  """

  def __init__(self,
               package,
               workspace,
               store,
               clang_session=None,
               parse_pool=None,
               session_cache_dir=None,
               compile_commands=None,
               compile_db_timeout_s=None,
               compile_db_max_groups=None,
               parse_idle_timeout_s=120,
               env_include_dirs=(),
               env_cmake_env=None,
               manifests=()):
    self._package = package
    self._workspace = workspace
    self._store = store
    self._clang_session = clang_session
    self._parse_pool = parse_pool
    self._session_cache_dir = session_cache_dir
    self._compile_commands = compile_commands
    self._compile_db_timeout_s = compile_db_timeout_s
    self._compile_db_max_groups = compile_db_max_groups
    self._parse_idle_timeout_s = float(parse_idle_timeout_s)
    self._env_include_dirs = tuple(env_include_dirs or ())
    self._env_cmake_env = dict(env_cmake_env or {})
    #: Flag resolution scratch: resolved once per run, then published
    #: into RunState for the run stats.
    self._flag_groups = None
    self._flag_source = None
    self._compile_db_fallbacks = []
    #: Per-package adapter instances ({language: adapter}), built
    #: once by :meth:`adapters` and reused for every file of this
    #: package and by the downstream naming stages. Each instance is
    #: bound to this package's root directory and detects its own
    #: import roots from the on-disk tree (see
    #: ``LanguageAdapter.detect_import_roots``), so symbol naming is
    #: phrased against the package's importable roots — a
    #: ``src/``-layout package named ``pkg`` mints ``pkg.…`` names,
    #: ``src/pkg.…``.
    self._adapters = None
    #: Package manifests (from the loader) handed to each adapter's
    #: scope hook; empty when the caller supplied none.
    self._manifests = tuple(manifests or ())
    #: Memoized scope verdict: (declared set | None, fallback set).
    self._scope_cache = None

  def adapters(self):
    """The per-package adapter instances: ``{language: adapter}``.

    One instance per language the package participates in, each bound
    to the package root (only the session-backed instance additionally
    receives the rescue hook). Construction runs each adapter's
    on-disk root detection; the first non-empty finding is published
    onto the package record (``import_roots``/``import_origin``)
    before any persistence, so what is stored is exactly what naming
    used. Memoized: instances hold no per-file state, so one map
    serves the whole run; parallel workers that need their own copies
    construct fresh instances against the same root.
    """
    if self._adapters is None:
      ensure_adapters_registered()
      built = {}
      for language in self._package.languages or ():
        adapter_cls = adapter_for_language(language)
        if adapter_cls is None:
          continue
        if adapter_cls.REQUIRES_SESSION_PARSE:
          built[language] = adapter_cls(self._workspace, rescue_fn=self._rescue_parse)
        else:
          built[language] = adapter_cls(self._workspace)
      for adapter in built.values():
        roots, origin = adapter.detected_roots
        if roots and not tuple(getattr(self._package, "import_roots", ()) or ()):
          self._package.import_roots = roots
          self._package.import_origin = origin
          break
      self._adapters = built
    return self._adapters

  def _probed_system_include_dirs(self):
    """Case-2 system dirs: toolchain probe ∪ environment headers.

    The probe (``<driver> -E -xc++ -v``) asks the toolchain itself for
    its include search path; the result is memoized on the backend. No
    session/backend, or no compiler driver on the host → ``None``: the
    gate then falls back to the adapter's compiler-internal name set
    (the documented degradation contract). Environment-folder header
    dirs (layer B.4.2) join unconditionally, so env-resolvable angle
    includes classify KNOWN even before the provider is indexed.
    """
    dirs = ()
    if self._clang_session is not None:
      try:
        dirs = self._clang_session.backend.system_include_dirs() or ()
      except Exception:
        dirs = ()
    merged = tuple(dict.fromkeys(list(dirs) + list(self._env_include_dirs)))
    return merged or None

  def _flags_schema_for(self, flag_groups):
    """Cache-schema tag for one session parse (Part B layer B.4.2).

    Legacy values stay byte-identical when no environment contribution
    is active (``None`` heuristic, ``"cdb-v1"`` DB); with env headers
    or a configure env the tag gains ``+env-<digest>`` — a short hash
    of the sorted resolved paths plus the sorted ``name=value``
    configure-env pairs — so a warm degraded cache built without them
    is never reused with them, and a changed env set re-partitions.
    """
    base = "cdb-v1" if flag_groups is not None else None
    if not self._env_include_dirs and not self._env_cmake_env:
      return base
    parts = list(self._env_include_dirs)
    parts.extend(
        f"{name}={value}" for name, value in sorted(self._env_cmake_env.items()))
    digest = hashlib.sha1("\n".join(sorted(parts)).encode("utf-8")).hexdigest()[:8]
    return f"{base or 'heuristic'}+env-{digest}"

  def _record_flag_degradation(self, reason, detail):
    """One compile-db → heuristic degradation (a tally event).

    Appended to `compile_db_fallbacks` (surfaced via run stats) and
    warned at point of occurrence, so the run log says *why* a
    package got heuristic flags without flipping the exit code.
    """
    self._compile_db_fallbacks.append((reason, detail))
    _LOG.warning("Compile-db fallback[%s] for %s: %s", reason, self._package.package_id,
                 detail)

  def _flag_groups_for(self, package_root):
    """Resolved flag_groups for one package, or ``None`` (heuristic).

    Resolved once per run and cached. Every resolution failure —
    missing tool, configure crash, unusable DB — is soft (the resolver
    returns ``None``) and the heuristic wrapper flags stay in charge,
    exactly as before this feature. The configured mode strings come
    from `config.py` (`compile_commands`: "auto"/"off"/path).
    """
    if self._flag_source is not None:
      return self._flag_groups
    mode = self._compile_commands or "auto"
    if mode == "off":
      self._flag_source = "off"
      return None
    entries, source = resolve_flag_source(
        package_root,
        mode=mode,
        on_degradation=self._record_flag_degradation,
        timeout_s=(self._compile_db_timeout_s if self._compile_db_timeout_s is not None
                   else DEFAULT_GENERATE_TIMEOUT_S),
        max_groups=(self._compile_db_max_groups
                    if self._compile_db_max_groups is not None else DEFAULT_MAX_GROUPS),
        generate=None,
        env=self._env_cmake_env or None)
    if entries is None:
      self._flag_source = "heuristic"
      _LOG.info("Compile-db unavailable for %s: heuristic flags", package_root)
      return None
    self._flag_source = source
    self._flag_groups = build_flag_groups(
        entries,
        package_root,
        max_groups=(self._compile_db_max_groups
                    if self._compile_db_max_groups is not None else DEFAULT_MAX_GROUPS),
        on_degradation=self._record_flag_degradation)
    _LOG.info("Compile-db %s for %s", source, package_root)
    return self._flag_groups

  def _session_parse(self):
    """One isolated parse pass per session backend; outcome|None.

    The package parse runs in a freshly spawned child (see
    parsing/executor.py): the parent never loads libclang or pyslang.
    The injected ``clang_session`` stays the clang-capability flag
    and the system-include probe source; the slang capability is
    probed by module availability (``find_spec``, never imported).
    On executor failure (crash/exception/hang) the run raises — a
    session-backed language has no structural fallback to degrade
    into. Mixed ``cpp``+``sv`` packages run both passes; outcomes
    merge by relative path with per-language file filtering.
    """
    # Only adapters declaring REQUIRES_SESSION_PARSE opt this package
    # into the session passes at all; a missing backend capability is
    # raised by `run()` before this point.
    package = self._package
    session_languages = [
        language for language in package.languages
        if (adapter_for_language(language) is not None and
            adapter_for_language(language).REQUIRES_SESSION_PARSE)
    ]
    if not session_languages:
      return None
    outcomes = []
    for language in session_languages:
      outcome = self._session_parse_for(language)
      if outcome is not None:
        outcomes.append(outcome)
    if not outcomes:
      return None
    if len(outcomes) == 1:
      return outcomes[0]
    return _merge_outcomes(outcomes)

  def _session_parse_for(self, language):
    """One backend's isolated parse for one language; outcome|None."""
    adapter_cls = adapter_for_language(language)
    backend = _session_backend_of(adapter_cls)
    if backend == "clang" and self._clang_session is None:
      return None
    if backend == "slang" and not _slang_available(adapter_cls):
      return None
    # Per-file opt-in mirrors the language-level one: in a mixed
    # package only this backend's language files enter its pass; the
    # rest keep their structural parse (or their own backend's pass)
    # below. SV files keep manifest order verbatim (Q1); the sorted
    # fallback comes from `walk_source_files` order when no filelist
    # declares an order.
    sv_order = _sv_manifest_order(self, adapter_cls) if backend == "slang" else ()
    files = []
    for rel, _full in walk_source_files(self._workspace):
      file_adapter = get_adapter(rel)
      if (file_adapter is not None and
          file_adapter.LANGUAGE_NAME == adapter_cls.LANGUAGE_NAME and
          _session_backend_of(file_adapter) == backend and self._in_scope(rel)):
        files.append(rel)
    files = _order_sv_files(files, sv_order)
    if not files:
      return None
    workspace = os.path.realpath(self._workspace)
    if backend == "slang":
      adapter = self.adapters().get(adapter_cls.LANGUAGE_NAME)
      request = ParseRequest(
          package_root=workspace,
          files=files,
          texts_by_rel=None,
          cache_dir=None,
          flag_groups=None,
          flags_schema=None,
          include_dirs=(),
          backend="slang",
          defines=tuple(getattr(adapter, "declared_defines", lambda: ())()),
          sv_include_dirs=tuple(
              getattr(adapter, "declared_include_dirs", lambda: ())()),
      )
    else:
      flag_groups = self._flag_groups_for(workspace)
      request = ParseRequest(
          package_root=workspace,
          files=files,
          texts_by_rel=None,
          cache_dir=self._session_cache_dir,
          flag_groups=flag_groups,
          # DB flags parse under the cdb-v1 cache schema so a future
          # flag-semantics bump invalidates only those caches (heuristic
          # keys stay byte-identical, warm caches keep hitting).
          flags_schema=self._flags_schema_for(flag_groups),
          include_dirs=self._env_include_dirs,
          backend="clang",
      )
    try:
      reply = ParseExecutor(idle_timeout_s=self._parse_idle_timeout_s).run(request)
    except Exception as exc:
      raise IndexingError(
          f"Parse executor failed for {self._package.package_id}: "
          f"{exc} — session indexing has no structural fallback to degrade "
          "into") from exc
    if reply.failure is not None:
      raise IndexingError(
          f"Isolated parse failed for {self._package.package_id}: "
          f"{reply.failure.reason} ({reply.failure.detail}) — session indexing "
          "has no structural fallback to degrade into")
    # The child's outcome is already the record the pipeline consumes
    # (symbols, resolve_events, imports_by_file, tus_parsed); downstream
    # stages are unchanged, and the per-file rescue ladder keeps
    # existing untouched for clang-down environments.
    return reply.outcome

  def _run_parse(self, request):
    """Run one ParseRequest; pool when wired, else a one-shot child.

    Both paths watch the same idle watchdog: a silent child dies at
    ``parse_idle_timeout_s`` of no heartbeats regardless of which
    runner owns it.
    """
    if self._parse_pool is not None:
      return self._parse_pool.run(request)
    return ParseExecutor(idle_timeout_s=self._parse_idle_timeout_s).run(request)

  def _rescue_parse(self, target, content, package_root=None):
    """Single-file rescue through the spawned child; ParseResult|None.

    Signature matches the adapters' ``rescue_fn`` hook (the adapter
    resolves ``target`` to an absolute path; the child re-derives the
    package-root-relative name via realpath, so either form works).
    ``None`` (clang down, child crash/hang, or every parse fatal)
    degrades to the structural result — the adapters' documented
    fallback contract.

    Symbols are filtered to the target file: the session walk
    attributes each cursor by its defining ``location.file``, so the
    outcome also carries the closure's headers — whereas the old
    per-file wrapper parse over-attributed them to the rescue target.
    Resolve events from a rescue parse are dropped: the package-level
    session pass already produced the run's verdict evidence, and the
    old per-file backend never fed the run's event ledger either.
    """
    real_root = os.path.realpath(package_root or os.path.dirname(target))
    rel = os.path.relpath(target, real_root).replace(os.sep, "/")
    flag_groups = self._flag_groups_for(real_root)
    request = ParseRequest(package_root=real_root,
                           files=[rel],
                           texts_by_rel={rel: content},
                           cache_dir=self._session_cache_dir,
                           flag_groups=flag_groups,
                           flags_schema=self._flags_schema_for(flag_groups),
                           include_dirs=self._env_include_dirs)
    reply = self._run_parse(request)
    if reply.failure is not None:
      return None
    outcome = reply.outcome
    symbols = [s for s in outcome.symbols if s.relative_path == rel]
    if not symbols:
      return None
    imports = outcome.imports_by_file.get(rel) or ()
    adapter_cls = get_adapter(rel)
    grouped = (adapter_cls.session_import_groups(imports)
               if adapter_cls is not None else {})
    # `backend="libclang"` stays literal: this function *is* the
    # clang rescue, so the tag names the implementation, not a
    # language branch.
    return ParseResult(symbols=symbols,
                       module_imports=ModuleImports.build(imports=grouped),
                       module_header=None,
                       backend="libclang")

  def _parse_admitted_slang(self, rel, adapter_cls):
    """Single-file slang session for a reachability-admitted file.

    Mirrors ``_rescue_parse``: dispatch one file through the worker
    (``backend="slang"``), keep only ``rel``'s symbols and imports,
    and build the ``ParseResult`` in session shape. Returns ``None``
    when the child fails (failure → caller records nothing, the
    admitted file stays unparsed rather than blocking the run).
    """
    adapter = self.adapters().get(adapter_cls.LANGUAGE_NAME)
    defines = ()
    incdirs = ()
    if adapter is not None:
      try:
        defines = tuple(getattr(adapter, "declared_defines", lambda: ())() or ())
      except Exception:
        defines = ()
      try:
        incdirs = tuple(getattr(adapter, "declared_include_dirs", lambda: ())() or ())
      except Exception:
        incdirs = ()
    request = ParseRequest(package_root=self._workspace,
                           files=(rel,),
                           backend="slang",
                           defines=defines,
                           sv_include_dirs=incdirs)
    reply = self._run_parse(request)
    if reply.failure is not None:
      return None
    outcome = reply.outcome
    symbols = [s for s in outcome.symbols if s.relative_path == rel]
    imports = outcome.imports_by_file.get(rel) or ()
    grouped = adapter_cls.session_import_groups(imports)
    return ParseResult(symbols=symbols,
                       module_imports=ModuleImports.build(imports=grouped),
                       module_header=None,
                       backend="slang-session")

  def _scope_sets(self):
    """(declared, fallback) path sets from the adapters' scope hooks.

    Each language adapter declares its surface from the package
    manifests (``declared_source_files``); a language declaring
    nothing falls back to the tree for that language. ``fallback``
    holds every walk-discovered source path; ``declared`` is the
    union of declarations, or ``None`` when no adapter declared
    anything usable. Memoized — scope is computed once per stage.
    """
    if self._scope_cache is not None:
      return self._scope_cache
    fallback = set()
    for rel, _full in walk_source_files(self._workspace):
      if get_adapter(rel) is not None:
        fallback.add(rel)
    declared = set()
    declared_any = False
    for adapter in self.adapters().values():
      declared_files = adapter.declared_source_files(self._manifests)
      if declared_files is not None:
        declared_any = True
        declared.update(declared_files)
    if not declared_any:
      self._scope_cache = (None, fallback)
    else:
      self._scope_cache = (declared & fallback, fallback)
    return self._scope_cache

  def _in_scope(self, rel):
    """Whether ``rel`` belongs to the declared surface (or fallback)."""
    declared, fallback = self._scope_sets()
    if declared is None:
      return rel in fallback
    return rel in declared

  def _admit_reached(self, results, state):
    """Admit include-reached files outside the declared surface.

    Manifests that enumerate a partial surface (SV filelists naming
    packages but not every transitively-included header) leave
    declared files including undeclared ones. Each admitted file's
    imports are re-resolved through its adapter's ``include_candidates``
    (the gate ladder's own machinery, include dirs included); a
    candidate landing on a tree file admits it, and the closure
    repeats until no new file is admitted. Files are parsed now and
    added to ``results``/state exactly like walk-discovered files.
    Returns the set of files still excluded by the scope verdict.
    """
    declared, fallback = self._scope_sets()
    if declared is None:
      return set()
    admitted = set(declared)
    pending = list(declared)
    adapters = self.adapters()
    while pending:
      includer = pending.pop()
      result = results.get(includer)
      if result is None or result.module_imports is None:
        continue
      adapter_cls = get_adapter(includer)
      instance = adapters.get(adapter_cls.LANGUAGE_NAME) if adapter_cls else None
      if instance is None:
        continue
      evidence_dirs = self._evidence_include_dirs(includer)
      raws = [
          raw for strings in result.module_imports.imports.values() for raw in strings
      ]
      for raw in raws:
        for candidate in instance.include_candidates(raw, includer, evidence_dirs):
          posix = candidate.replace(os.sep, "/")
          if posix in fallback and posix not in admitted:
            admitted.add(posix)
            pending.append(posix)
            self._parse_admitted(posix, results, state)
        # Package-import reachability: an import naming a declared
        # package/module admits the (unique) undeclared file whose
        # anchor names match. Anchors come from the adapter hook, so
        # the rule stays language-blind; ambiguity admits nothing.
        roots = instance.import_roots(raw)
        if roots and "::" in raw:
          head = raw.split("::", 1)[0]
          matches = [
              rel for rel in fallback - admitted
              if head in instance.local_module_names(rel, self._workspace)
          ]
          if len(matches) == 1:
            admitted.add(matches[0])
            pending.append(matches[0])
            self._parse_admitted(matches[0], results, state)
    return fallback - admitted

  def _evidence_include_dirs(self, rel):
    """Build-evidence include dirs for one file (gate parity).

    Mirrors the gate stage: specific flag group wins, fallback
    group covers the rest; directories are workspace-relativized and
    contained. Generic path handling only — flag shapes are the
    C++ evidence module's business, read here as plain values.
    """
    if not self._flag_groups:
      return ()
    workspace_root = os.path.realpath(self._workspace)
    specific = {}
    fallback_dirs = []
    for flags, files in self._flag_groups:
      dirs = []
      for directory in include_dirs_from_flags(flags):
        if workspace_root and not os.path.isabs(directory):
          directory = os.path.join(workspace_root, directory)
        try:
          rel_dir = os.path.relpath(os.path.realpath(directory), workspace_root)
        except (OSError, ValueError):
          continue
        if rel_dir.startswith(".." + os.sep) or rel_dir == "..":
          continue
        dirs.append(rel_dir.replace(os.sep, "/"))
      if "" in files or rel in files:
        fallback_dirs = dirs
      for member in files:
        specific[member] = dirs
    if rel in specific:
      return tuple(specific[rel])
    return tuple(fallback_dirs)

  def _parse_admitted(self, rel, results, state):
    """Parse one reachability-admitted file into ``results``/state."""
    full = os.path.join(self._workspace, *rel.split("/"))
    adapter_cls = get_adapter(rel)
    if adapter_cls is None:
      return
    try:
      with open(full, "rb") as handle:
        source_bytes = handle.read()
      source_text = source_bytes.decode("utf-8", errors="replace")
      if _session_backend_of(adapter_cls) == "slang":
        # Slang is session-only now: dispatch a single-file session
        # through the worker (same pool path as `_rescue_parse`) and
        # keep only this file's symbols/imports.
        result = self._parse_admitted_slang(rel, adapter_cls)
        if result is None:
          return
      else:
        adapter = self.adapters().get(adapter_cls.LANGUAGE_NAME)
        if adapter is None:
          return
        result = adapter.extract_file(rel, source_text, package_root=self._workspace)
    except Exception as error:  # parse failure never kills the run
      _LOG.warning("Parse failed for %s: %s", rel, error)
      return
    results[rel] = result
    state.parse.file_texts[rel] = source_text
    self._store.put_file(self._package.package_id, rel, source_text)
    self._store.set(
        "filestamp", f"{self._package.package_id}:{rel}", {
            **file_stamp(full),
            "content_hash":
                "sha256:" + hashlib.sha256(source_bytes).hexdigest(),
        })

  def run(self, state):
    """Parse every dispatchable file; errors skip with a warning.

    Parse stage of the pipeline. Produces one ParseResult per source file
    containing ExtractedSymbol records and ModuleImports.

    C++ packages hard-require the clang session: without it the stage
    raises (install the indexer extra) — attribution needs real
    declaration evidence, and structural spelling-only parsing cannot
    provide it. With it, the single covering pass replaces
    O(files x closure) per-file parses; the per-file ladder stays as
    the fallback for any file the session could not cover.

    Parse flow per file:

      source_bytes (open in binary) -> utf-8 decode (replace errors)
      -> adapter_cls.parse(full, source_text) -> ParseResult
        - symbols: ExtractedSymbol per definition (name, qualified_name,
          kind, signature, parameters, line spans, ast_hash)
        - module_imports: raw import/include strings from the file header
        - module_header: comments/docstrings at top of file

    Non-source files (manifests, docs) are skipped silently — they are
    not parse targets.

    Failure handling:
      - Decode/read errors: logged, file skipped, continue
      - Adapter exceptions: logged, file skipped, continue
      - Session-derived imports keep bracket spellings (<...> for
        system includes, "..." for local) so the gate can distinguish
        them later
      - Symbols are keyed by relative path (posix separators) so they
        match the gate's import roots
    """
    # A session-backed language without its backend is a hard fail,
    # never a silent structural degradation: declaration evidence
    # cannot be invented from spelling alone. Capability is
    # per-backend: clang needs the injected session, slang needs
    # the pyslang module present.
    for language in self._package.languages:
      adapter_cls = adapter_for_language(language)
      if not _session_capable(self, adapter_cls):
        backend = adapter_cls.SESSION_BACKEND or "a session backend"
        raise IndexingError(
            f"{adapter_cls.LANGUAGE_NAME} indexing requires {backend}: "
            "install the indexer extra (pip install 'ai-librarian[index]') "
            f"— package {self._package.package_id} cannot be parsed")
    session = self._session_parse()
    by_rel = {}
    if session is not None:
      for symbol in session.symbols:
        by_rel.setdefault(symbol.relative_path, []).append(symbol)
    (results, parsed, parse_exceptions, zero_symbol_files,
     present_files) = self._walk_and_parse(state, session, by_rel)
    declared, fallback = self._scope_sets()
    excluded = self._admit_reached(results, state)
    state.parse.scope_fallback_files = tuple(sorted(fallback))
    state.parse.scope_source = "manifest" if declared is not None else "fallback"
    state.parse.scope_files = len(results)
    state.parse.scope_excluded = len(excluded)
    state.parse.parse_errors = dict(parse_exceptions, **zero_symbol_files)
    state.parse.parse_exceptions = parse_exceptions
    state.parse.zero_symbol_files = zero_symbol_files
    state.parse.resolve_events = session.resolve_events if session else []
    state.parse.session_files_covered = (session.files_covered if session else 0)
    for manifest_path in STORED_MANIFEST_PATHS:
      if os.path.isfile(os.path.join(self._workspace, manifest_path)):
        present_files.add(manifest_path)
    state.parse.present_files = tuple(sorted(present_files))
    # Publish the run-scoped parse outputs: the gate reads the
    # system-include probe as a *value*, so it never needs a live
    # ParseStage, and the run stats read the flag resolution report.
    state.parse.system_include_dirs = self._probed_system_include_dirs()
    state.parse.flag_groups = self._flag_groups
    state.parse.flag_source = self._flag_source
    state.parse.compile_db_fallbacks = list(self._compile_db_fallbacks)
    _LOG.info("Parsed %s files (%s session TUs)", parsed,
              session.tus_parsed if session else "no")
    return results

  def _walk_and_parse(self, state, session, by_rel):
    """Walk the workspace and parse every in-scope dispatchable file.

    Session-attributed symbols (``by_rel``) ride along for files the
    session covered; everything else goes through its adapter. Parse
    failures are recorded, never raised. Returns the accumulated
    ``(results, parsed, parse_exceptions, zero_symbol_files,
    present_files)`` for `run` to stamp scope state onto.
    """
    results = {}
    parsed = 0
    parse_exceptions = {}
    zero_symbol_files = {}
    present_files = set()
    for rel, full in walk_source_files(self._workspace):
      adapter_cls = get_adapter(rel)
      if adapter_cls is None:
        continue  # non-source files (manifests, docs) are not errors
      if not self._in_scope(rel):
        continue  # outside the manifest-declared surface
      try:
        with open(full, "rb") as handle:
          source_bytes = handle.read()
        source_text = source_bytes.decode("utf-8", errors="replace")
        if session is not None and rel in by_rel:
          # Session-derived imports keep the written bracket spellings;
          # the owning adapter groups them into identical raw strings.
          raws = session.imports_by_file.get(rel, ())
          result = ParseResult(symbols=list(by_rel[rel]),
                               module_imports=ModuleImports.build(
                                   imports=adapter_cls.session_import_groups(raws)),
                               module_header=None,
                               backend="clang-session")
        elif _session_backend_of(adapter_cls) == "slang":
          # Slang is session-only now: the structural per-file path is
          # gone. Files the session did not cover (empty result) get
          # an empty-but-stored result built from the session shape —
          # file text/filestamp still stored, recorded zero-symbol.
          raws = session.imports_by_file.get(rel, ()) if session else ()
          result = ParseResult(symbols=[],
                               module_imports=ModuleImports.build(
                                   imports=adapter_cls.session_import_groups(raws)),
                               module_header=None,
                               backend="slang-session")
        else:
          adapter = self.adapters().get(adapter_cls.LANGUAGE_NAME)
          if adapter is None:
            adapter = adapter_cls(self._workspace, rescue_fn=self._rescue_parse)
          result = adapter.extract_file(rel, source_text, package_root=self._workspace)
      except Exception as error:  # parse failure never kills the run
        parse_exceptions[rel] = str(error)
        _LOG.warning("Parse failed for %s: %s", rel, error)
        continue
      if not result.symbols and result.module_imports is not None:
        # A parsed-but-empty result on a non-trivial file is how
        # structural parse degradation surfaces (the whole file
        # devolves into one error node); never silently zero-symbol.
        empty_note = ("Parsed but produced no symbols (possible "
                      "unparsable region); see parse_health")
        zero_symbol_files[rel] = empty_note
        _LOG.warning("Parse produced no symbols for %s: %s", rel, empty_note)
      results[rel] = result
      state.parse.file_texts[rel] = source_text
      present_files.add(rel)
      self._store.put_file(self._package.package_id, rel, source_text)
      self._store.set(
          "filestamp", f"{self._package.package_id}:{rel}", {
              **file_stamp(full),
              "content_hash":
                  "sha256:" + hashlib.sha256(source_bytes).hexdigest(),
          })
      parsed += 1
    return (results, parsed, parse_exceptions, zero_symbol_files, present_files)
