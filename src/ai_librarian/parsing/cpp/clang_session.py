"""Single-session libclang extraction for one package (R3 Phase A).

The R3 native extraction path. Instead of parsing every file through
its own libclang translation unit — O(files x closure), because every
wrapper TU re-preprocesses the same headers (~12 min for abseil-cpp) —
a **session** parses a small covering set of TUs once and attributes
each cursor to the file that defines it (``cursor.location.file``):
one parse serves the whole closure. Measured on abseil-cpp: 14.0s for
the entire closure vs ~12 min for per-file wrapper TUs.

This module is the session hub: the ClangSession class (lifecycle,
wrapper construction, parse_package orchestration). Its moving parts
live in three siblings:

  - clang_plan: covering-plan heuristics (include-graph, flag
    partitions, batch chunking) and the wrapper-argv builder
  - clang_walk: the cursor walk mapping cursors to ExtractedSymbol
  - clang_cache: AST-replay cache (save/reload, events/def-keys I/O)

Data flow:

  package source files -> session setup (probe toolchain include dirs)
  -> build covering TU set (one TU per .cpp/.hpp that includes all
     headers it needs, plus a header-only TU for pure-header symbols)
  -> parse all TUs in one libclang Index session
  -> walk cursors, attribute each by cursor.location.file to its
     defining file
  -> dedup symbols seen through multiple TUs
  -> the walk also collects unresolved include spellings, and the
     events file folds them into ResolveEvents per includer
  -> atomic events/def-keys files next to the cached ASTs make the
     next run able to replay instead of re-parse

Session modules are imported by the pipeline's isolated parse worker
(see parsing/worker.py): the import goes through the spawn-start
child, so keep module-level imports tame (clang.cindex stays a
deferred, in-function import here).
"""

import os
import shutil
import tempfile
import time

from ai_librarian.parsing.cpp.clang_cache import (
    _BATCH_SEP,
    _cache_key,
    _collect_events,
    _dedup,
    _directive_scan,
    _fold_definitions,
    _read_def_keys,
    _read_events,
    _read_rel_text,
    _save_ast,
    _write_atomic,
    _write_def_keys,
    _write_events,
)
from ai_librarian.parsing.cpp.clang_ng_backend import (
    ClangBackend,
    ClangUnavailable,
    _directive_text,
    _extent_text,
    _joined_extents,
    comment_index,
    is_function_local,
)
from ai_librarian.parsing.cpp.clang_plan import (
    _BATCH_SIZE,
    _SOURCE_SUFFIXES,
    _batches,
    _partition_plan,
    _read_file_text,
    _wrapper_args,
    _wrapper_name,
    umbrella_candidates,
)
from ai_librarian.parsing.cpp.clang_walk import walk_symbols
from ai_librarian.parsing.proto import ParseOutcome, ResolveEvent


def _collect_headers(tu_cursor, headers_by_file, package_root):
  """Fold one batch TU's module-header context into ``headers_by_file``.

  Single pass: each cursor is classified once and attributed to its
  defining file (realpath-mapped package-relative, same rule as
  ``walk_symbols``). Cursors outside the package root are skipped —
  ``module_header`` feeds prompt context for *package* files, so
  stdlib/abs-elsewhere headers from the closure contribute nothing and
  the walk cost stays proportional to package cursors only.
  """
  root_real = os.path.realpath(package_root)
  # Explicit stack, not ``walk_preorder``: the recursive binding
  # generator throws RecursionError inside its ctypes visitor on deep
  # template ASTs (abseil-style), silently truncating the walk. Same
  # traversal order, bounded Python depth. realpath is memoized: a
  # 346k-cursor TU repeats a handful of file names, and the syscall per
  # cursor dominated the walk (measured: the filter was ~6s of a 6s
  # batch walk before memoization).
  realpath_memo = {}
  stack = [tu_cursor]
  while stack:
    c = stack.pop()
    # Children always join the stack: the recursive walk yielded
    # descendants of out-of-package cursors too (a macro expansion or
    # instantiation can anchor a child back inside the package), and
    # the loop body's ``continue`` never pruned recursion.
    stack.extend(reversed(list(c.get_children())))
    loc = c.location.file
    if loc is None:
      continue
    name = loc.name
    real = realpath_memo.get(name)
    if real is None:
      real = os.path.realpath(name)
      realpath_memo[name] = real
    if not real.startswith(root_real + os.sep):
      continue
    rel = os.path.relpath(real, root_real).replace(os.sep, "/")
    kind = c.kind.name
    if kind == "USING_DIRECTIVE":
      entry = headers_by_file.setdefault(rel, {
          "constants": [],
          "using_directives": [],
          "import_lines": []
      })
      entry["using_directives"].append(_joined_extents(c))
    elif kind == "MACRO_DEFINITION":
      name = c.spelling
      directive = _directive_text(c, kind)
      value = directive[len(f"#define {name}"):].strip()
      entry = headers_by_file.setdefault(rel, {
          "constants": [],
          "using_directives": [],
          "import_lines": []
      })
      entry["constants"].append((name, value))
    elif kind == "INCLUSION_DIRECTIVE":
      entry = headers_by_file.setdefault(rel, {
          "constants": [],
          "using_directives": [],
          "import_lines": []
      })
      entry["import_lines"].append(_directive_text(c))
    elif kind == "ENUM_CONSTANT_DECL":
      entry = headers_by_file.setdefault(rel, {
          "constants": [],
          "using_directives": [],
          "import_lines": []
      })
      entry["constants"].append((c.spelling, _extent_text(c)))
    elif kind == "VAR_DECL" and not is_function_local(c):
      tokens = [t.spelling for t in c.get_tokens()]
      if "=" not in tokens:
        continue
      value = " ".join(tokens[tokens.index("=") + 1:]).rstrip(";")
      entry = headers_by_file.setdefault(rel, {
          "constants": [],
          "using_directives": [],
          "import_lines": []
      })
      entry["constants"].append((c.spelling, value))


class ClangSession:
  """Single-session clang extraction over one package closure.

  Attributes:
    backend: The ``ClangBackend`` this session drives (constructed by
      the caller, or one fresh instance when omitted). The Index
      memo and the toolchain prefix live on the backend, not here.
  """

  def __init__(self, backend=None):
    self.backend = backend or ClangBackend()

  def toolchain_prefix(self):
    """Dir of the loaded libclang shared object (realpath).

    Delegates to the backend's memo — the clang binary's own headers
    (libc++, builtin includes) are loaded from this prefix — e.g.
    ``.../site-packages/clang/native/libcxx/algorithm`` — so resolution
    events under it are toolchain evidence without any hand-curated
    directory list. System dirs (``/usr/include``) are deliberately NOT
    under it: installable packages (boost etc.) install there and must
    fall through to the registry ladder like any other external root.
    """
    return self.backend.toolchain_prefix()

  def _parse_wrapper(self, index, wrapper_path, args):
    """Parse one wrapper TU from its on-disk file (save-able AST)."""
    import clang.cindex as cindex

    return index.parse(
        wrapper_path,
        args=args,
        options=cindex.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD,
    )

  def _reload_cached(self,
                     ast_dir,
                     symbols,
                     events,
                     package_root,
                     rel_files,
                     headers_by_file=None,
                     progress=None):
    """Reload a full prior session: per-batch ASTs + events side file.

    Symbols and resolve events reload from the ASTs / events file;
    definition-preference keys do NOT: they are replayed from the
    ``def_keys`` side file by the caller, because is_definition() on a
    lazily deserialized AST can disagree with the original parse.
    Leading comments are re-derived from the reloaded TUs (the same
    token index the parse path builds), so a warm reload produces the
    same symbols — and the same summary freshness hashes — as a cold
    parse; without them every documented symbol would re-summarize on
    each cache hit.

    Returns False when any batch AST is missing — the events side file
    is only trusted when every batch AST replays, mirroring the whole
    plan's ASTs being present (a crash between the two writes falls
    through to a fresh parse). Module-header context folds into
    ``headers_by_file`` (when given) from the re-opened ASTs.
    """
    try:
      ast_paths = sorted(name for name in os.listdir(ast_dir) if name.endswith(".ast"))
    except OSError:
      return False
    if not ast_paths:
      return False
    # The comment-index candidate list is AST-independent: building it
    # once, not once per reloaded TU (it was O(tus x files) stat calls).
    comment_files = [(os.path.realpath(os.path.join(package_root, rel)),
                      os.path.getsize(os.path.join(package_root, rel)))
                     for rel in rel_files
                     if os.path.exists(os.path.join(package_root, rel))]
    try:
      for i, name in enumerate(ast_paths):
        ast_path = os.path.join(ast_dir, name)
        if progress is not None:
          # Heartbeat per reloaded TU: a reload re-walks every batch
          # AST (parse-strength work) with no batch-boundary heartbeats
          # of its own, so without this the idle watchdog killed
          # healthy warm children and misreported the run as
          # "hang ... startup".
          progress(i, [name])
        tu = self.backend.index().read(ast_path)
        comments_by_file = comment_index(tu, comment_files)
        walk_symbols(tu.cursor,
                     symbols, {},
                     package_root,
                     comments_by_file=comments_by_file)
        _collect_headers(tu.cursor, headers_by_file or {}, package_root)
      for line in _read_events(os.path.join(ast_dir, "events")):
        spelling, includer, resolved, diagnosed = line
        events.append(
            ResolveEvent(spelling=spelling if spelling else None,
                         includer=includer,
                         resolved_path=resolved,
                         diagnosed=diagnosed))
      return True
    except Exception:  # pragma: no cover - cache is best-effort
      symbols.clear()
      events.clear()
      return False

  def parse_package(self,
                    package_root,
                    files=None,
                    texts_by_rel=None,
                    cache_dir=None,
                    progress=None,
                    flag_groups=None,
                    flags_schema=None,
                    include_dirs=()):
    """Single-session extraction over the package closure.

    Args:
      progress: Optional callback ``(tus_done, batch_files)`` invoked
        before each wrapper-TU parse. Used by the isolation worker as a
        heartbeat: the parent kills a child only after IDLE silence,
        never on total elapsed time, so a slow legitimate parse is
        never interrupted. ``None`` (default) keeps standalone use
        unchanged.

      package_root: Absolute include root for every wrapper TU.
      files: Explicit package-relative file list to cover. When omitted
        the session walks ``package_root`` for C++ sources itself
        (headers and translation units — a ``.cpp`` is itself an
        includer whose unresolved spellings are verdict evidence).
      flags_schema: Optional cache-schema tag for DB-flag parses
        (``"cdb-v1"``); folded into the AST cache key so a future
        schema bump invalidates only compile-commands caches. ``None``
        (heuristic flags) leaves the key byte-identical to the
        pre-flags session, so existing warm caches keep hitting.
      texts_by_rel: Optional ``{rel_path: source text}`` snapshot from
        the structural pass (every package file was read exactly once);
        drives the include-graph umbrella scan without re-reading disk.
        When omitted the session falls back to reading each candidate
        file itself (standalone callers).
      cache_dir: Optional directory for the AST persistence cache.
      flag_groups: Optional ``((flags_tuple, files_tuple), ...)`` —
        resolved compile_commands.json flags per file (see
        ``parsing.compile_db``). Files named in a group parse with
        those flags instead of the heuristic wrapper flags; the group
        with the empty ``files`` tuple is the representative set for
        every remaining package file. ``None`` keeps the heuristic
        flags for every file (backward compatible).
      include_dirs: Optional environment-folder header directories
        appended to every wrapper argv as ``-isystem`` (layer B.4.2);
        supplements heuristic and compile-DB flag partitions alike.
        The caller folds the set into ``flags_schema`` so cached
        parses partition on it.

    Returns:
      ParseOutcome(symbols, resolve_events, parse_time_s, backend=
      "clang-session", tus_parsed, files_covered).

    Raises:
      ClangUnavailable: lib missing, package root gone, or every parse
        failed fatally.
    """
    root = os.path.realpath(package_root)
    if not os.path.isdir(root):
      raise ClangUnavailable(f"package root vanished: {package_root}")
    if files is None:
      rel_files = []
      for current, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in names:
          if name.endswith(_SOURCE_SUFFIXES):
            rel = os.path.relpath(os.path.join(current, name),
                                  root).replace(os.sep, "/")
            rel_files.append(rel)
      rel_files.sort()
    else:
      rel_files = sorted(files)
    if not rel_files:
      raise ClangUnavailable(f"no C++ files under: {root}")

    started = time.monotonic()
    index = self.backend.index()
    # One text cache for the whole run: the include graph, the
    # written-spelling scan, and the batch event pairing all read
    # from it — package files are read exactly once per run.
    texts_by_rel = dict(texts_by_rel or {})
    plan = umbrella_candidates(root, set(rel_files), texts_by_rel)
    # Written spellings of EVERY package file, plan-independently:
    # the verdict ladder needs each includer's directives even when
    # the file was covered by resolution without batch membership —
    # verdicts must never depend on covering-plan order. Missing
    # cache entries are read from disk here and stored back, so the
    # batch event pairing reuses the same single read per file.
    imports_by_file = {}
    for rel in rel_files:
      text = texts_by_rel.get(rel)
      if not text:
        text = _read_file_text(root, rel)
        texts_by_rel[rel] = text or ""
      if not text:
        continue
      for _line, raw, _angle in _directive_scan(text):
        imports_by_file.setdefault(rel, set()).add(raw)
    # Flags partition the covering plan: files sharing one canonical
    # flag-set may share a wrapper TU (a `-DFOO` must never leak into a
    # file compiled without it). Heuristic mode (``flag_groups=None``)
    # is one partition with no extra flags — plan order and batching
    # stay exactly as they were.
    partitions = _partition_plan(plan, flag_groups)
    plan_key = _cache_key(root, plan, cache_dir, flag_groups, flags_schema)
    # Wrappers are themselves C++ sources — they must never live where
    # a workspace walk can see them. Persisted artifacts (per-batch
    # ASTs, the events side file) go to cache_dir; wrappers always go
    # to an ephemeral dir that is deleted at scope exit.
    ast_dir = None
    if cache_dir:
      ast_dir = os.path.join(cache_dir, plan_key)
      os.makedirs(ast_dir, exist_ok=True)
    work_dir = tempfile.mkdtemp(prefix="ailib-session-")
    events_path = os.path.join(ast_dir or work_dir, "events")
    def_keys_path = os.path.join(ast_dir or work_dir, "def_keys")
    try:
      symbols, events = [], []
      # (symbol_id, file, span) of walked definition rows — the
      # definition-preference signal for _fold_definitions.
      def_keys = set()
      headers_by_file = {}
      if ast_dir and os.path.exists(events_path) and os.path.exists(def_keys_path):
        # Reload path: the persisted events side file already carries
        # the full extraction of the SAME covering plan; symbols reload
        # from the per-batch ASTs. When the ASTs are missing or stale
        # (a crash between event and AST writes), fall through to the
        # full parse. Written spellings are re-derived above, so the
        # reload outcome is complete without touching the ASTs.
        if self._reload_cached(ast_dir,
                               symbols,
                               events,
                               root,
                               rel_files,
                               progress=progress):
          # def_keys are replayed from the side file, NOT re-derived
          # from the saved ASTs: libclang deserializes function bodies
          # lazily, so is_definition() on a re-opened AST can differ
          # from the full parse (abseil warm/cold dep_tree_hash drift).
          def_keys.update(_read_def_keys(def_keys_path))
          return ParseOutcome(
              symbols=_fold_definitions(_dedup(symbols), def_keys),
              resolve_events=events,
              imports_by_file={
                  rel: sorted(spells) for rel, spells in imports_by_file.items()
              },
              parse_time_s=time.monotonic() - started,
              backend="clang-session",
              tus_parsed=0,
              files_covered=len(rel_files))
      (symbols, events, def_keys, tus_parsed,
       covered) = self._run_batches(index, root, rel_files, texts_by_rel, partitions,
                                    ast_dir, work_dir, include_dirs, progress,
                                    headers_by_file)
      if cache_dir:
        _write_def_keys(def_keys_path, def_keys)
        _write_events(events_path, events)
      return ParseOutcome(
          symbols=_fold_definitions(_dedup(symbols), def_keys),
          resolve_events=events,
          imports_by_file={
              rel: sorted(spells) for rel, spells in imports_by_file.items()
          },
          parse_time_s=time.monotonic() - started,
          backend="clang-session",
          tus_parsed=tus_parsed,
          files_covered=len(covered),
          headers_by_file=headers_by_file)
    finally:
      shutil.rmtree(work_dir, ignore_errors=True)

  def _run_batches(self, index, root, rel_files, texts_by_rel, partitions, ast_dir,
                   work_dir, include_dirs, progress, headers_by_file):
    """Parse every flag partition's batches; accumulate the outcome.

    Owns the session's accumulator state (symbols, events, coverage,
    definition keys, TU count) as locals and returns them. The
    per-batch body is one cohesive block: wrapper-TU construction,
    parse, symbol walk, coverage credit, event dedupe. Coverage is
    partition-local (see the loop comment); resolution coverage
    crosses partitions via ``covered``.
    """
    import clang.cindex as cindex

    symbols, events = [], []
    covered = set()
    seen_events = {}
    tus_parsed = 0
    # Comment-index candidates are batch-independent (see the
    # per-batch comment_index call): realpath + stat once per session.
    comment_files = [(os.path.realpath(os.path.join(root, rel)),
                      os.path.getsize(os.path.join(root, rel)))
                     for rel in rel_files
                     if os.path.exists(os.path.join(root, rel))]
    # (symbol_id, file, span) of walked definition rows — the
    # definition-preference signal for _fold_definitions.
    def_keys = set()
    for flags, partition_files in partitions:
      # Flags partition the plan; each partition covers its own
      # share. Symbol coverage is partition-local: a TU parsed under
      # one partition's flags may preprocess (and thus "cover") a
      # file owned by another partition, but its symbols were
      # extracted with the wrong flags (macro definitions left
      # unexpanded, conditional code mis-selected). Only resolution
      # coverage crosses partitions — the early-exit below is
      # therefore per-partition, gated on this partition's files.
      # Seeded empty: coverage earned under another partition's
      # flags (including mere include resolution) never satisfies
      # this partition's obligation to parse its files itself.
      covered_in_partition = set()
      for batch in _batches(partition_files, covered_in_partition, chunk=_BATCH_SIZE):
        if progress is not None:
          # Heartbeat BEFORE the parse: if this TU wedges, the last
          # heartbeat names exactly the batch being parsed.
          progress(tus_parsed, list(batch))
        # One aggregate wrapper TU for up to _BATCH_SIZE uncovered
        # files: a single parse pre-processes the shared closure once
        # for the whole batch (the R3 cost win vs per-file wrapper
        # TUs, which re-preprocessed the closure 173x on abseil).
        includer_rel = _BATCH_SEP.join(batch)
        wrapper_source = "".join(f'#include "{rel}"\n' for rel in batch)
        # A saved AST (CPCH) records the wrapper TU's ABSOLUTE path;
        # a reload re-opens that path, so the wrapper must outlive
        # the parse. Cache runs persist the wrapper next to its AST
        # under a deterministic content-derived name (same plan ->
        # same name -> no accumulation, no cross-package collision —
        # the plan key already separates packages). Standalone runs
        # keep the ephemeral dir. The write is atomic: a concurrent
        # reload must never observe a half-written wrapper.
        wrapper_dir = ast_dir or work_dir
        wrapper_path = os.path.join(wrapper_dir, _wrapper_name(includer_rel))
        _write_atomic(wrapper_path, wrapper_source, prefix=".wrapper-")
        tu = self._parse_wrapper(index, wrapper_path,
                                 _wrapper_args(root, flags, include_dirs=include_dirs))
        tus_parsed += 1
        fatal = any(d.severity >= cindex.Diagnostic.Error
                    for d in tu.diagnostics
                    if d.location.file is None)
        if fatal and not tu.cursor:
          continue  # wrapper TU never loaded: try the next batch
        seen_ids = {}
        before = len(symbols)
        # Leading-comment index for this TU (see
        # ``clang_ng_backend.comment_index``): every package file is
        # offered, files outside this batch's closure are skipped by
        # the helper's ``get_file`` probe. The candidate list is
        # batch-independent, so it is built once per session, not per
        # batch (it was O(batches x files) stat calls).
        comments_by_file = comment_index(tu, comment_files)
        walk_symbols(tu.cursor, symbols, seen_ids, root, def_keys, comments_by_file)
        # Module-header context rides the same walk: using-directives,
        # macro/constexpr constants, include lines — collected per
        # defining file and returned in the outcome.
        _collect_headers(tu.cursor, headers_by_file, root)
        self._credit_coverage(symbols[before:], covered, covered_in_partition,
                              partition_files)
        if progress is not None:
          # Heartbeat AFTER the batch's walk: the idle watchdog
          # measures silence, and a slow-but-progressing walk (a
          # 346k-cursor template-heavy TU takes minutes of CPU) must
          # never look hung. The pre-parse heartbeat alone left the
          # whole walk window silent, so the watchdog killed healthy
          # children mid-batch and misreported the failure as
          # "hang ... startup".
          progress(tus_parsed, list(batch))
        # Directive scans need the includer's text — including files
        # covered by RESOLUTION (not batch membership): their records
        # still stream directives whose written spelling the verdict
        # ladder needs. Package files are read once per run.
        for rel in batch:
          _read_rel_text(root, rel, texts_by_rel)
        target_events = _collect_events(tu, includer_rel, root, texts_by_rel)
        self._record_events(target_events, events, seen_events, covered,
                            covered_in_partition, partition_files, root)
        if ast_dir:
          try:
            _save_ast(tu, os.path.join(ast_dir, f"batch-{tus_parsed}.ast"))
          except Exception:  # pragma: no cover - cache is best-effort
            pass
        if len(covered_in_partition) >= len(partition_files):
          break
    return symbols, events, def_keys, tus_parsed, covered

  def _credit_coverage(self, new_symbols, covered, covered_in_partition,
                       partition_files):
    """Credit walked symbols' files as covered (both scopes).

    Resolution coverage crosses partitions via ``covered``; symbol
    coverage stays inside ``covered_in_partition`` so a TU parsed
    under another partition's flags cannot satisfy this partition.
    """
    for symbol in new_symbols:
      covered.add(symbol.relative_path)
      if symbol.relative_path in partition_files:
        covered_in_partition.add(symbol.relative_path)

  def _record_events(self, target_events, events, seen_events, covered,
                     covered_in_partition, partition_files, root):
    """Dedupe one batch's resolve events and credit resolved files.

    Batches share their closure: the same (spelling, includer) event
    re-emits in every batch that re-includes the file. A resolved
    event beats an unresolved inference for the same spelling: the
    scan against real record targets is strictly better evidence
    than the empty-targets scan.
    """
    for event in target_events:
      key = (event.spelling, event.includer, bool(getattr(event, "diagnosed", False)))
      if key in seen_events:
        if not event.resolved_path:
          continue
        prior = seen_events[key]
        if prior.resolved_path:
          continue
        seen_events[key] = event
        events.remove(prior)
      else:
        seen_events[key] = event
      events.append(event)
      if event.resolved_path:
        rel = os.path.relpath(event.resolved_path, root).replace(os.sep, "/")
        if not rel.startswith(".."):
          covered.add(rel)
          # Resolution evidence is flag-insensitive (an include
          # resolves either way), so it may satisfy this
          # partition's batching too — but only for files this
          # partition owns, or the count could trip the break.
          if rel in partition_files:
            covered_in_partition.add(rel)
