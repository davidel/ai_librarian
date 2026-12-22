"""The parse stage: parse dispatch for one package.

Collects the in-scope file set, stamps the store, and dispatches one
batch parse per language (``adapter.parse(files)``). The parent never
loads libclang or pyslang; worker-backed parses run in a freshly
spawned child (see parsing/executor.py), with the dispatch wiring
handed to the adapters via ``ParseContext``. Flag resolution
(compile_commands.json) stays here — it is build-evidence plumbing,
not parse strategy.
"""

import hashlib
import importlib.util
import logging
import os
import subprocess

from ai_librarian.indexer.errors import IndexingError
from ai_librarian.indexer.include_index import include_dirs_from_flags
from ai_librarian.indexer.source_loader import STORED_MANIFEST_PATHS
from ai_librarian.indexer.sources import file_stamp, walk_source_files
from ai_librarian.parsing.base import (
    ParseContext,)
from ai_librarian.parsing.cpp.compile_db import (
    DEFAULT_GENERATE_TIMEOUT_S,
    DEFAULT_MAX_GROUPS,
    build_flag_groups,
    resolve_flag_source,
)
from ai_librarian.parsing.executor import ParseExecutor
from ai_librarian.parsing.language_registry import (
    adapter_for_language,
    ensure_registered,
    get_adapter,
)

_LOG = logging.getLogger(__name__)


def _jdk_available():
  """Whether a Java compiler is on PATH (probe via subprocess only).

  The parent process must never import anything Java; the probe is an
  availability check only — the parse child spawns ``javac``/``java``.
  Mirrors the slang capability gate: a worker-backed language whose
  toolchain is missing is a hard capability gap, not a silent
  degradation, so the caller gets an install hint instead of empty
  results.

  Returns:
    bool: True when ``javac -version`` exits 0 within the timeout.
  """
  try:
    result = subprocess.run(
        ["javac", "-version"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
  except (OSError, subprocess.SubprocessError):
    return False
  return result.returncode == 0


def _go_available():
  """Whether the Go toolchain is on PATH (probe via subprocess only).

  The parent process must never import anything Go; the probe is an
  availability check only — the parse child builds and spawns the
  go/types extractor. Mirrors the JDK gate: a worker-backed language
  whose toolchain is missing is a hard capability gap, not a silent
  degradation.

  Returns:
    bool: True when ``go version`` exits 0 within the timeout.
  """
  try:
    result = subprocess.run(
        ["go", "version"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
  except (OSError, subprocess.SubprocessError):
    return False
  return result.returncode == 0


def _slang_available(adapter_cls):
  """Whether the slang backend module is importable (never imported here).

  The parent process must never load pyslang (isolation rule); the
  probe is an availability check only — the parse child imports it.
  Kept as the one capability probe the stage needs: the stage raises
  when a worker language's capability is missing (the caller should
  install the matching extra), but never reasons about *how* a
  language parses.
  """
  module = getattr(adapter_cls, "SESSION_MODULE", None) or "pyslang"
  try:
    return importlib.util.find_spec(module) is not None
  except (ImportError, ValueError):
    return False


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
      ensure_registered()
      built = {}
      for language in self._package.languages or ():
        adapter_cls = adapter_for_language(language)
        if adapter_cls is None:
          continue
        built[language] = adapter_cls(self._workspace)
        # The ParseContext (worker wiring) is attached per run by
        # `_parse_context`; instances here are scope/naming-bound only.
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

  def _run_parse(self, request):
    """Run one ParseRequest; pool when wired, else a one-shot child.

    Both paths watch the same idle watchdog: a silent child dies at
    ``parse_idle_timeout_s`` of no heartbeats regardless of which
    runner owns it. This is the ``run_parse`` wiring handed to the
    adapters via the ParseContext — the stage runs requests, the
    adapters decide what requests exist.
    """
    if self._parse_pool is not None:
      return self._parse_pool.run(request)
    return ParseExecutor(idle_timeout_s=self._parse_idle_timeout_s).run(request)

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
      # One-file batch through the owning adapter's public parse —
      # the strategy (slang single-file pass, clang synthetic TU) is
      # the adapter's business, invisible here.
      adapter = self.adapters().get(adapter_cls.LANGUAGE_NAME)
      if adapter is None:
        return
      outcome = adapter.parse([rel])
      result = outcome.get(rel)
      if result is None:
        return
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

    Worker-backed languages (C++ via libclang, SV via pyslang) hard-
    require their backend: without it the stage raises (install the
    indexer extra) — attribution needs real semantic evidence. The
    stage itself only collects, stamps, and dispatches: how each
    language parses lives inside its adapter's batch ``parse``.

    Parse flow:

      walk (scope filter) -> per-language batch -> adapter.parse(files)
        - each entry: ParseResult (symbols, module_imports, backend)
        - imports keep written bracket spellings (<...> system,
          "..." local) so the gate can distinguish them later
        - symbols are keyed by relative path (posix separators) so
          they match the gate's import roots

    Non-source files (manifests, docs) are skipped silently — they are
    not parse targets.

    Failure handling:
      - Decode/read errors: logged, file skipped, continue
      - Whole-batch adapter failures: logged per file, run continues
      - Per-file soft failures (``None`` entries): parse exceptions
    """
    # A worker-backed language without its backend capability is a
    # hard fail, never a silent degradation: declaration evidence
    # cannot be invented from spelling alone. The check is per
    # WORKER_KIND — pure infrastructure, not a parse strategy.
    for language in self._package.languages:
      adapter_cls = adapter_for_language(language)
      if adapter_cls is None or not adapter_cls.WORKER_KIND:
        continue
      if adapter_cls.WORKER_KIND == "clang" and self._clang_session is None:
        raise IndexingError(
            f"cpp indexing requires libclang: install the indexer extra "
            f"(pip install 'ai-librarian[index]') — package "
            f"{self._package.package_id} cannot be parsed")
      if adapter_cls.WORKER_KIND == "slang" and not _slang_available(adapter_cls):
        raise IndexingError(f"sv indexing requires pyslang: install the indexer extra "
                            f"(pip install 'ai-librarian[index]') — package "
                            f"{self._package.package_id} cannot be parsed")
      if adapter_cls.WORKER_KIND == "java" and not _jdk_available():
        raise IndexingError(
            f"java indexing requires a JDK (javac): install OpenJDK "
            f"(e.g. apt-get install -y openjdk-25-jdk-headless) — package "
            f"{self._package.package_id} cannot be parsed")
      if adapter_cls.WORKER_KIND == "go" and not _go_available():
        raise IndexingError(f"go indexing requires the Go toolchain: install golang-go "
                            f"(e.g. apt-get install -y golang-go) — package "
                            f"{self._package.package_id} cannot be parsed")
    ctx = self._parse_context()
    (results, parsed, parse_exceptions, zero_symbol_files,
     present_files) = self._walk_and_parse(state, ctx)
    declared, fallback = self._scope_sets()
    excluded = self._admit_reached(results, state)
    state.parse.scope_fallback_files = tuple(sorted(fallback))
    state.parse.scope_source = "manifest" if declared is not None else "fallback"
    state.parse.scope_files = len(results)
    state.parse.scope_excluded = len(excluded)
    state.parse.parse_errors = dict(parse_exceptions, **zero_symbol_files)
    state.parse.parse_exceptions = parse_exceptions
    state.parse.zero_symbol_files = zero_symbol_files
    state.parse.resolve_events = list(ctx.resolve_events)
    state.parse.session_files_covered = ctx.files_covered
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
    _LOG.info("Parsed %s files (%s worker TUs)", parsed, ctx.tus_parsed)
    return results

  def _parse_context(self):
    """The ParseContext handed to the adapters: wiring, not strategy."""
    ctx = ParseContext(run_parse=self._run_parse,
                       flag_groups_for=self._flag_groups_for,
                       flags_schema_for=self._flags_schema_for,
                       session_cache_dir=self._session_cache_dir,
                       env_include_dirs=self._env_include_dirs,
                       manifests=self._manifests)
    for adapter in self.adapters().values():
      adapter.parse_ctx = ctx
    return ctx

  def _walk_and_parse(self, state, ctx):
    """Collect the in-scope file set, then parse it per language.

    The walk only *collects* (scope filter, text pre-read, stamps);
    parsing itself is one batch ``adapter.parse(files)`` per language —
    the stage never reasons about how a language parses. Returns the
    accumulated ``(results, parsed, parse_exceptions,
    zero_symbol_files, present_files)`` for `run` to stamp scope
    state onto.
    """
    results = {}
    parse_exceptions = {}
    zero_symbol_files = {}
    present_files = set()
    # Collect: group in-scope files by language, pre-reading each
    # file's text (the adapters receive it via ``ctx.texts`` instead
    # of re-reading) and storing the per-file stamps as we go.
    by_language = {}
    order = []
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
      except Exception as error:
        parse_exceptions[rel] = str(error)
        _LOG.warning("Read failed for %s: %s", rel, error)
        continue
      state.parse.file_texts[rel] = source_text
      present_files.add(rel)
      self._store.put_file(self._package.package_id, rel, source_text)
      self._store.set(
          "filestamp", f"{self._package.package_id}:{rel}", {
              **file_stamp(full),
              "content_hash":
                  "sha256:" + hashlib.sha256(source_bytes).hexdigest(),
          })
      language = adapter_cls.LANGUAGE_NAME
      if language not in by_language:
        by_language[language] = []
        order.append(language)
      by_language[language].append(rel)
    # Parse: one batch call per language, in walk order. A
    # fundamentally unusable backend (worker crash, missing grammar)
    # fails the whole language's batch into parse exceptions —
    # per-file soft failures come back as ``None`` entries instead.
    ctx.texts = {
        rel: state.parse.file_texts[rel] for rels in by_language.values() for rel in rels
    }
    for language in order:
      adapter = self.adapters().get(language)
      if adapter is None:
        adapter_cls = adapter_for_language(language)
        adapter = adapter_cls(self._workspace, parse_ctx=ctx)
      adapter.parse_ctx = ctx
      try:
        language_results = adapter.parse(by_language[language])
      except Exception as error:  # parse failure never kills the run
        for rel in by_language[language]:
          parse_exceptions[rel] = str(error)
        _LOG.warning("Parse failed for %s batch: %s", language, error)
        continue
      for rel in by_language[language]:
        result = language_results.get(rel)
        if result is None:
          parse_exceptions[rel] = (f"{language} parse produced no result "
                                   "for this file")
          continue
        if (not result.symbols and result.module_imports is not None and
            not getattr(result, "verified_empty", False)):
          # A parsed-but-empty result on a non-trivial file is how
          # parse degradation surfaces; never silently zero-symbol.
          # Exception: a worker-backed session that POSITIVELY states
          # the file is legitimately empty (toolchain build-tag
          # exclusion, or declares nothing the symbol vocabulary
          # models) — that is verified evidence, not degradation.
          empty_note = ("Parsed but produced no symbols (possible "
                        "unparsable region); see parse_health")
          zero_symbol_files[rel] = empty_note
          _LOG.warning("Parse produced no symbols for %s: %s", rel, empty_note)
        results[rel] = result
    parsed = len(results)
    return (results, parsed, parse_exceptions, zero_symbol_files, present_files)
