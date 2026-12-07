"""Single-session libclang extraction for one package (R3 Phase A).

The R3 native extraction path. Instead of parsing every file through
its own libclang translation unit — O(files x closure), because every
wrapper TU re-preprocesses the same headers (~12 min for abseil-cpp) —
a **session** parses a small covering set of TUs once and attributes
each cursor to the file that defines it (``cursor.location.file``):
one parse serves the whole closure. Measured on abseil-cpp: 14.0s for
the entire closure vs ~12 min for per-file wrapper TUs.

Data flow:

  package source files -> session setup (probe toolchain include dirs)
  -> build covering TU set (one TU per .cpp/.hpp that includes all
     headers it needs, plus a header-only TU for pure-header symbols)
  -> parse all TUs in one libclang Index session
  -> walk cursors, attribute each by cursor.location.file to its
     defining source file
  -> produce ParseResult{symbols, imports_by_file, resolve_events,
     tus_parsed} for the pipeline

Why a session beats per-file TUs:

  * Per-file wrapper TU: each file's TU #includes every header it
    touches, re-preprocessing the same system headers thousands of
    times across a package. O(files x closure) preprocessing.
  * Session TU set: each header is preprocessed once per TU that
    actually needs it, and cursors are attributed to their defining
    file. Total preprocessing is bounded by TU count, not file count.

Why cursor.location.file attribution matters: without it, a header
pulled in by 50 TUs would have its symbols attributed to all 50 files
— over-attribution bloats the index and breaks change detection.
With it, each symbol is credited to exactly one defining file.

Symbol span coverage: the session walk captures both definition
coordinates (where the body is) and declaration coordinates (where
the header declares it), so fetch_symbol_source can show the body
while still linking to the header declaration.

Measured on abseil-cpp: 19,135 closure cursors / 5,106 unique symbols /
154 attributed files.

Covering set
  1. Umbrella-first: the file whose includes reference the most
     package siblings (max out-degree from the include graph — an
     umbrella is by definition the max-fanout file) is parsed as the
     first TU; the walk attributes every defining file in its closure.
  2. Greedy closure: after each parse, a package file is *covered*
     when a cursor is attributed to it OR clang resolved an include
     target at it (zero-symbol config headers are covered by
     resolution, not by cursors). Uncovered files get their own
     wrapper TU (the ``clang_ng_backend`` trick: a bare header cannot
     be a TU, so the session synthesizes ``#include "rel/path.h"``
     wrappers parsed with ``-I{package_root}``). Because each parse
     pulls in and covers its own closure, total preprocesses collapse
     from O(files x closure) to O(closure).

Resolution events
  ``tu.get_includes()`` emits the literal CXInclusionEvent stream:
  resolved (file, includer) pairs. Unresolved spellings surface as
  diagnostics on the wrapper source (``'x.h' file not found``). These
  are the R3 classification evidence:
  resolved-inside-package → INTERNAL rung;
  resolved-under-the-clang-binary's-own-prefix → toolchain rung;
  unresolved → EXTERNAL (root = first spelling segment).

AST persistence (the cache)
  ``TranslationUnit.save()``/``Index.read()`` keep a loaded AST warm:
  9.6 MB saved in 0.06s, 101,318 cursors reloaded in 0.00s on the
  abseil str_cat closure. This module only reads the AST (no
  reparse-after-reload is possible on unsaved buffers), so reloaded
  ASTs are first-class inputs. Cache keys fold in the clang version
  and a fingerprint of the covering plan, so any content or toolchain
  change invalidates naturally. ``tu.get_includes()`` is NOT called on
  a reloaded AST (deserialized TU behavior is not part of the verified
  contract) — resolve events are persisted next to the AST and
  reloaded from the side file.
"""

import hashlib
import os
import re
import shutil
import tempfile
import time
import uuid

# Wire types live in proto.py — the picklable contract between the
# pipeline parent and the libclang child (see parsing/worker.py).
from ai_librarian.parsing.clang_ng_backend import (
    KIND_MAP,
    SKIP_KINDS,
    ClangBackend,
    ClangUnavailable,
    collect_calls,
    qualified_name,
    usr_hash,
)
from ai_librarian.parsing.proto import ParseOutcome, ResolveEvent

#: Uncovered files per aggregate wrapper TU. One parse covers a whole
#: batch's closure in a single preprocess (the R3 cost win); 32 keeps
#: single-parse time at a few seconds on abseil-sized closures.
_BATCH_SIZE = 32

#: Batch includers are synthetic (``a.h+b.h+...``); resolve events from
#: them must not be attributed to any real includer file.
_BATCH_SEP = "+"

#: File extensions the session covers (headers AND sources: a .cpp is
#: itself an includer whose unresolved spellings are verdict evidence).
_SOURCE_SUFFIXES = (".h", ".hpp", ".hh", ".hxx", ".cc", ".cpp", ".cxx", ".c", ".inc")

#: Matches the quoted spelling in clang's unresolved-include
#: diagnostics: ``'nope_missing_zzz.h' file not found``.
_UNRESOLVED_RE = re.compile(r"'([^']+)'\s+file not found")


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

  def _reload_cached(self, ast_dir, symbols, events, package_root):
    """Reload a full prior session: per-batch ASTs + events side file.

    Symbols and resolve events reload from the ASTs / events file;
    definition-preference keys do NOT: they are replayed from the
    ``def_keys`` side file by the caller, because is_definition() on a
    lazily deserialized AST can disagree with the original parse.

    Returns False when any batch AST is missing — the events side file
    is only trusted when the whole plan's ASTs are present (a crash
    between the two writes falls through to a fresh parse).
    """
    try:
      ast_paths = sorted(name for name in os.listdir(ast_dir) if name.endswith(".ast"))
    except OSError:
      return False
    if not ast_paths:
      return False
    try:
      for name in ast_paths:
        tu = self.backend.index().read(os.path.join(ast_dir, name))
        walk_symbols(tu.cursor, symbols, {}, package_root)
      for line in _read_events(os.path.join(ast_dir, "events")):
        spelling, includer, resolved = line
        events.append(
            ResolveEvent(spelling=spelling if spelling else None,
                         includer=includer,
                         resolved_path=resolved))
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
                    flags_schema=None):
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

    Returns:
      ParseOutcome(symbols, resolve_events, parse_time_s, backend=
      "clang-session", tus_parsed, files_covered).

    Raises:
      ClangUnavailable: lib missing, package root gone, or every parse
        failed fatally.
    """
    import clang.cindex as cindex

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
      covered = set()
      seen_events = set()
      tus_parsed = 0
      # (symbol_id, file, span) of walked definition rows — the
      # definition-preference signal for _fold_definitions.
      def_keys = set()
      if ast_dir and os.path.exists(events_path) and os.path.exists(def_keys_path):
        # Reload path: the persisted events side file already carries
        # the full extraction of the SAME covering plan; symbols reload
        # from the per-batch ASTs. When the ASTs are missing or stale
        # (a crash between event and AST writes), fall through to the
        # full parse. Written spellings are re-derived above, so the
        # reload outcome is complete without touching the ASTs.
        if self._reload_cached(ast_dir, symbols, events, root):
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
      for flags, partition_files in partitions:
        # Flags partition the plan; each partition covers its own
        # share. The whole early-exit applies across partitions.
        if len(covered) >= len(rel_files):
          break
        for batch in _batches(partition_files, covered, chunk=_BATCH_SIZE):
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
          tu = self._parse_wrapper(index, wrapper_path, _wrapper_args(root, flags))
          tus_parsed += 1
          fatal = any(d.severity >= cindex.Diagnostic.Error
                      for d in tu.diagnostics
                      if d.location.file is None)
          if fatal and not tu.cursor:
            continue  # wrapper TU never loaded: try the next batch
          seen_ids = {}
          before = len(symbols)
          walk_symbols(tu.cursor, symbols, seen_ids, root, def_keys)
          for symbol in symbols[before:]:
            covered.add(symbol.relative_path)
          # Directive scans need the includer's text — including files
          # covered by RESOLUTION (not batch membership): their records
          # still stream directives whose written spelling the verdict
          # ladder needs. Package files are read once per run.
          for rel in batch:
            _read_rel_text(root, rel, texts_by_rel)
          target_events = _collect_events(tu, includer_rel, root, texts_by_rel)
          for event in target_events:
            # Batches share their closure: the same (spelling, includer)
            # event re-emits in every batch that re-includes the file.
            key = (event.spelling, event.includer)
            if key in seen_events:
              continue
            seen_events.add(key)
            events.append(event)
            if event.resolved_path:
              rel = os.path.relpath(event.resolved_path, root).replace(os.sep, "/")
              if not rel.startswith(".."):
                covered.add(rel)
          if ast_dir:
            try:
              _save_ast(tu, os.path.join(ast_dir, f"batch-{tus_parsed}.ast"))
            except Exception:  # pragma: no cover - cache is best-effort
              pass
          if len(covered) >= len(rel_files):
            break
      if ast_dir:
        try:
          _write_events(events_path, events)
          _write_def_keys(def_keys_path, def_keys)
        except Exception:  # pragma: no cover - cache is best-effort
          pass
      return ParseOutcome(symbols=_fold_definitions(_dedup(symbols), def_keys),
                          resolve_events=events,
                          imports_by_file={
                              rel: sorted(set_) for rel, set_ in imports_by_file.items()
                          },
                          parse_time_s=time.monotonic() - started,
                          backend="clang-session",
                          tus_parsed=tus_parsed,
                          files_covered=len(covered))
    finally:
      shutil.rmtree(work_dir, ignore_errors=True)


#: Wrapper-filename mark: the aggregate wrapper TU the session parses
#: (outside the package root, under the cache dir) is bookkeeping, not
#: a package file — the walk filters it by this prefix.
_WRAPPER_PREFIX = "__ai_librarian_session_"


def _wrapper_name(rel_path):
  """Deterministic wrapper filename for one package-relative file."""
  digest = hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:12]
  return f"{_WRAPPER_PREFIX}{digest}.cpp"


def _read_file_text(package_root, rel):
  """One file's text, or None when unreadable ( vanished / binary)."""
  try:
    with open(os.path.join(package_root, rel), encoding="utf-8",
              errors="replace") as handle:
      return handle.read()
  except OSError:
    return None


def _include_graph(package_root, files, texts_by_rel=None):
  """Package include graph from written directives: (out_degree, popularity).

  ``out_degree`` maps each file to the number of *distinct* package
  files its includes reference (dedup — repeated includes of the same
  header inflate nothing); ``popularity`` maps each file to the number
  of distinct files that reference it (reverse degree). Spellings are
  matched on the bare path (quotes/brackets stripped); only refs that
  actually point at package files count — system or unknown spellings
  inflate nothing.

  ``texts_by_rel`` is the structural pass's text snapshot (every file
  was read exactly once); missing entries are read from disk here —
  the scan is one cheap pass over source text, never a parse.
  """
  file_set = set(files)
  targets_by_file = {}
  for rel in sorted(file_set):
    text = (texts_by_rel or {}).get(rel)
    if text is None:
      text = _read_file_text(package_root, rel)
    if not text:
      continue
    targets = set()
    for _no, raw, _angle in _directive_scan(text):
      path = raw.strip().strip('"<>').strip()
      if path in file_set:
        targets.add(path)
    if targets:
      targets_by_file[rel] = targets
  out_degree = {rel: len(targets) for rel, targets in targets_by_file.items()}
  popularity = {}
  for targets in targets_by_file.values():
    for target in targets:
      popularity[target] = popularity.get(target, 0) + 1
  return out_degree, popularity


def umbrella_candidates(package_root, files, texts_by_rel=None):
  """Files to try as the first covering TU, best-first.

  Pure include-graph heuristics, cheapest evidence first:

  1. Max out-degree (see :func:`_include_graph`): the file whose
     includes name the most package siblings — a true umbrella by
     construction, generalizing ``absl/absl.h`` and ``pybind11.h``
     without hard-coding any ecosystem layout.
  2. Package-namesake: the file whose stem matches the package
     directory name (``fmt/fmt.h``-style root headers), when the graph
     is silent.
  3. Popularity: the file most included by others (reverse-include
     degree from the same graph).
  4. Lexical remainder.

  Args:
    package_root: Absolute workspace root (include root).
    files: Package-relative file paths to order.
    texts_by_rel: Optional source snapshot (``{rel: text}``) from the
      structural pass; the graph falls back to reading disk otherwise.
  """
  file_set = set(files)
  candidates = []
  chosen = set()

  # 1. Umbrella by out-degree: highest fanout first (ties lexical).
  out_degree, popularity = _include_graph(package_root, file_set, texts_by_rel)
  for rel in sorted(out_degree, key=lambda item: (-out_degree[item], item)):
    candidates.append(rel)
    chosen.add(rel)

  # 2. Package-namesake header (stem == package dir stem).
  pkg_stem = os.path.basename(os.path.normpath(package_root))
  for rel in sorted(file_set):
    stem = os.path.splitext(os.path.basename(rel))[0]
    if rel not in chosen and stem == pkg_stem:
      candidates.append(rel)
      chosen.add(rel)

  # 3. Popularity: most-included files from the same graph, high to low.
  for rel in sorted((item for item in popularity if item not in chosen),
                    key=lambda item: (-popularity[item], item)):
    candidates.append(rel)
    chosen.add(rel)

  # 4. Lexical remainder.
  candidates.extend(rel for rel in sorted(file_set) if rel not in chosen)
  return candidates


def walk_symbols(cursor, out, seen_ids, package_root, def_keys=None):
  """Pre-order extraction with multi-file attribution.

  Backend-walk semantics: the same ``_KIND_MAP`` / ``_SKIP_KINDS`` /
  ``qualified_name`` / ``usr_hash`` tables as
  ``ClangBackend.walk_symbols``; the per-file filter is replaced by
  attribution to the *defining* file, mapped package-root-relative.
  Cursors outside the package root contribute no symbols — the same
  exclusion the backend's file filter applied.

  ``def_keys`` (optional) collects ``(symbol_id, rel, start)`` for
  cursor rows backed by a real definition — the fold signal that lets
  ``_dedup`` attribute a shared symbol to its defining file instead of
  the lexically-first declaration.
  """
  # Explicit stack, not ``walk_preorder``: package closures nest
  # template instantiations deep enough to overflow Python's recursion
  # limit through fresh closures — the failed ctypes visitor callback
  # silently drops the subtree it was visiting.
  stack = [cursor]
  while stack:
    c = stack.pop()
    _walk_one(c, out, seen_ids, package_root, def_keys)
    stack.extend(reversed(list(c.get_children())))


def _walk_one(c, out, seen_ids, package_root, def_keys=None):
  """Map one cursor into ExtractedSymbol (backend-walk semantics)."""
  from ai_librarian.models import ExtractedSymbol

  kind = c.kind.name
  if kind in SKIP_KINDS:
    return
  mapped = KIND_MAP.get(kind)
  if mapped is None:
    return
  ckind, _ = mapped
  loc = c.location.file
  if loc is None:
    return
  # Attribute through the realpath, matching the per-file backend's
  # rule: Bazel's compile_commands entries spell cursors through the
  # analysis execroot (a symlink farm whose targets are the real
  # workspace files), so the raw name can live outside the
  # package root while the file itself sits inside it.
  real = os.path.realpath(loc.name)
  rel = os.path.relpath(real, package_root).replace(os.sep, "/")
  if rel.startswith(".."):
    return
  # The aggregate wrapper TU is session bookkeeping, not a package
  # file: cursors landing on the wrapper (its own #include lines are
  # declaration contexts) must not surface as package symbols — the
  # zero-symbol accounting treats every rel key as a package file.
  if rel.startswith("clang-session/") and os.path.basename(rel).startswith(
      _WRAPPER_PREFIX):
    return
  qname = qualified_name(c)
  if not c.spelling or not qname:
    return
  # System-library leakage guard (backend rule): nested members of
  # std templates are attributed to the instantiating header.
  if qname.startswith("std::"):
    return
  # Definition-preference signal for the USR fold in _fold_defs: a
  # friend/forward declaration spells the same qualified name (same
  # symbol_id) as the definition, and without the fold the
  # lexically-first file wins attribution while the real definition
  # gets suffixed #2/#3 by the overload disambiguator. The walk keeps
  # function bodies, so is_definition() is exact here — unlike the
  # per-file backend, which strips bodies at parse time.
  is_def = bool(c.is_definition())
  parent_ref = c.semantic_parent
  parent_id = None
  if ckind == "method":
    parent_key = (parent_ref.kind.name, str(parent_ref.get_usr()))
    parent_id = seen_ids.get(parent_key)
    if parent_id is None:
      return
  start = c.extent.start.line + 1
  end = c.extent.end.line + 1
  symbol_id = ExtractedSymbol.make_symbol_id("", qname)
  seen_ids[(kind, str(c.get_usr()))] = symbol_id
  is_callable = ckind in ("function", "method")
  if is_def and def_keys is not None:
    def_keys.add((symbol_id, rel, start))
  body_calls = ()
  if is_callable and c.is_definition():
    body_calls = collect_calls(c)
  out.append(
      ExtractedSymbol(
          symbol_id=symbol_id,
          kind=ckind,
          qualified_name=qname,
          signature=c.spelling,
          relative_path=rel,
          start_line=start,
          end_line=end,
          # Deterministic content hash for clang-sourced symbols: the
          # USR is the semantic identity (rename-in = new symbol).
          ast_hash=usr_hash(c),
          docstring="",
          keywords=(),
          calls=body_calls,
          parent_symbol_id=parent_id,
          # Model contract: has_body=False is only meaningful for
          # callables (header decls later defined out of line).
          has_body=(bool(c.is_definition()) if is_callable else True),
      ))


#: Matches ``#include "x.h"`` / ``#include <x>`` anywhere on a line.
_INCLUDE_RE = re.compile(r'#\s*include\s*([<"][^">]*[">])')


def _directive_scan(text):
  """Line-anchored WRITTEN spellings: [(line_no, raw, is_angle)].

  ``raw`` keeps its bracket form (``<vector>``, ``"core.h"``) — the
  written spelling is the verdict key (``import_roots`` reads it);
  include *records* carry the resolved path instead, so the session
  scans the includer's text for the directive lines and pairs them
  with the resolution stream.
  """
  out = []
  for no, line in enumerate(text.splitlines(), start=1):
    match = _INCLUDE_RE.search(line)
    if match:
      out.append((no, match.group(1), match.group(1).startswith("<")))
  return out


def _collect_events(tu, includer_rel, package_root, text_by_rel):
  """Resolution events for one TU, keyed by written spelling.

  Include *records* resolve targets (realpaths) but never carry the
  written spelling, while unresolved diagnostics carry the spelling
  but not the resolved target — the session pairs them through the
  includer's directive scan: every directive line produces one event,
  resolved when the target is known, unresolved otherwise.
  """
  import clang.cindex as cindex

  # Include *records* expose only RESOLVED paths (the bindings never
  # carry the written spelling), so the session resolves each scanned
  # directive itself and checks the target against the record set.
  targets_by_source = {}
  for inc in tu.get_includes():
    if inc.include is None or inc.source is None:
      continue
    source = os.path.relpath(inc.source.name, package_root).replace(os.sep, "/")
    if source.startswith("..") or _BATCH_SEP in source:
      source = includer_rel
    targets_by_source.setdefault(source, set()).add(os.path.realpath(inc.include.name))
  events = []
  for source, targets in targets_by_source.items():
    text = text_by_rel.get(source)
    if text is None:
      continue
    source_abs = os.path.join(package_root, source)
    source_dir = os.path.dirname(source_abs)
    for _line, raw, is_angle in _directive_scan(text):
      stripped = raw[1:-1]
      candidates = []
      if not is_angle:
        candidates.append(os.path.join(source_dir, stripped))
      candidates.append(os.path.join(package_root, stripped))
      resolved = None
      for candidate in candidates:
        if os.path.realpath(candidate) in targets:
          resolved = os.path.realpath(candidate)
          break
      if resolved is None:
        # Angle spellings resolve through clang's own include dirs
        # (toolchain + system), which the session cannot reconstruct
        # from paths alone: fall back to a basename match against the
        # TU's record targets, package targets first (exact paths
        # above were already checked; same-basename ambiguity favors
        # the package copy over a toolchain one).
        base = stripped.split("/")[-1]
        for target in sorted(targets):
          if os.path.basename(target) == base:
            resolved = target
            break
      events.append(ResolveEvent(spelling=raw, includer=source, resolved_path=resolved))
  for diag in tu.diagnostics:
    if diag.severity < cindex.Diagnostic.Error:
      continue
    match = _UNRESOLVED_RE.search(diag.spelling)
    if match is None:
      continue
    # Attribution: a diagnostic's location is a real file (the TU's
    # own source), or a line in the batch wrapper (whose Nth include
    # is the Nth batch member — recoverable exactly).
    diag_file = diag.location.file
    if diag_file is not None:
      diag_rel = os.path.relpath(diag_file.name, package_root).replace(os.sep, "/")
      if not diag_rel.startswith("..") and _BATCH_SEP not in diag_rel:
        source = diag_rel
      else:
        source = includer_rel
    else:
      source = includer_rel
    if _BATCH_SEP in source:
      line = diag.location.line
      members = source.split(_BATCH_SEP)
      source = members[line - 1] if 0 < line <= len(members) else None
      if source is None:
        continue
    events.append(
        ResolveEvent(spelling=match.group(1), includer=source, resolved_path=None))
  return events


def _read_rel_text(root, rel, cache):
  """Read one package file's text into ``cache`` (best-effort)."""
  if rel in cache:
    return
  try:
    with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as handle:
      cache[rel] = handle.read()
  except OSError:
    cache[rel] = ""


def _save_ast(tu, ast_path):
  """Persist one batch AST atomically: tmp + fsync + rename.

  Two reasons: a torn ``.ast`` under its final name would make the
  reload path read a truncated AST (its exception fall-through discards
  the whole batch cache), and ``TranslationUnit.save`` does not
  reliably overwrite an existing file — the tmp-then-replace also
  sidesteps that. The tmp name must not pre-exist for the same reason.
  Concurrent sessions replacing the same path with identical content
  are safe (last-writer-wins).
  """
  tmp_path = os.path.join(os.path.dirname(ast_path), f".batch-{uuid.uuid4().hex}.tmp")
  try:
    tu.save(tmp_path)
    with open(tmp_path, "rb") as handle:
      os.fsync(handle.fileno())  # durable before the rename flips it
    os.replace(tmp_path, ast_path)
  except BaseException:
    try:
      os.unlink(tmp_path)
    except OSError:
      pass
    raise


def _wrapper_args(root, flags):
  """Wrapper TU argv for one flag partition.

  Base is the heuristic wrapper argv (``-x c++ -std=c++17 -I{root}
  -I{parent} -ferror-limit=0``); ``flags`` (compile_commands.json
  semantic flags) extend it. A DB-provided ``-std`` replaces the
  heuristic ``-std=c++17`` (clang keeps the last ``-std``; passing both
  invites confusion in diagnostics). The structural args stay
  session-owned: ``-ferror-limit=0`` always, ``-I{root}`` so
  unresolved spellings of package files keep surfacing as gate
  evidence, and ``-x c++`` forced for header/umbrella wrappers.
  """
  args = ["-x", "c++"]
  if not any(flag == "-std" or flag.startswith("-std=") for flag in flags):
    args.append("-std=c++17")
  args.extend(flags)
  args.extend([
      f"-I{root}",
      # Workspaces named like include roots (pybind11's
      # ``include/pybind11``) resolve their own ``<pybind11/...>``
      # spellings one level up — the per-file backend already parses
      # against the parent dir, so the session adds ``-I{parent}`` too.
      f"-I{os.path.dirname(root)}",
      # Unresolved-include diagnostics must survive semantic noise in
      # the closure: clang's default error limit aborts the parse
      # before it ever reports them.
      "-ferror-limit=0",
  ])
  return args


def _partition_plan(plan, flag_groups):
  """Split the covering plan into flag-affine partitions.

  Returns ``[(flags, files_in_plan_order), ...]``. ``flag_groups=None``
  yields exactly one heuristic partition holding ``plan`` itself, so
  plan order and batching are byte-identical to the pre-flags session.
  Files named in a group parse with that group's flags; unnamed files
  take the empty-files (representative) group's flags, or the
  heuristic baseline when no representative group is present.
  """
  if not flag_groups:
    return [((), plan)]
  files_flags = {}
  fallback_flags = ()
  for flags, files in flag_groups:
    canonical = tuple(flags)
    if files:
      for rel in files:
        files_flags[rel] = canonical
    else:
      fallback_flags = canonical
  grouped = {}
  for rel in plan:
    grouped.setdefault(files_flags.get(rel, fallback_flags), []).append(rel)
  return [(flags, grouped[flags]) for flags in sorted(grouped, key=lambda item: (item,))
         ]


def _batches(plan, covered, chunk=_BATCH_SIZE):
  """Groups of uncovered files for aggregate wrapper TUs (order kept)."""
  batch = []
  for rel in plan:
    if rel in covered:
      continue
    batch.append(rel)
    if len(batch) == chunk:
      yield batch
      batch = []
  if batch:
    yield batch


def _cache_key(package_root,
               covering_plan,
               cache_dir,
               flag_groups=None,
               flags_schema=None):
  """AST-cache filename stem: clang version + plan + flags fingerprint.

  Flags participate once they become data: a DB edit or regeneration
  must re-parse, never replay
  ASTs. ``flag_groups`` is already canonical plain data, so its repr is
  a stable fingerprint component.
  """
  import clang

  version = getattr(clang, "__version__", "unknown")
  # ``flags_schema`` partitions the cache without churning it: None
  # (heuristic flags) omits the tag so existing heuristic entries keep
  # hitting; a bump ("cdb-v1" → "cdb-v2", …) invalidates only the
  # compile-commands caches.
  schema_part = f"|flags_schema={flags_schema}" if flags_schema else ""
  blob = "|".join([
      os.path.realpath(package_root), version, "|".join(covering_plan),
      repr(flag_groups or ())
  ]) + schema_part
  return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _dedup(symbols):
  """Collapse the same cursor seen through several wrapper closures.

  Records are identical per (symbol_id, file, span); a later parse may
  upgrade a declaration row to a definition row, so prefer ``has_body``.
  Deterministic output order: (relative_path, symbol_id, start_line).
  """
  best = {}
  for symbol in symbols:
    key = (symbol.symbol_id, symbol.relative_path, symbol.start_line)
    held = best.get(key)
    if held is None or (symbol.has_body and not held.has_body):
      best[key] = symbol
  return sorted(best.values(),
                key=lambda s: (s.relative_path, s.symbol_id, s.start_line))


def _fold_definitions(symbols, def_keys):
  """Re-attribute shared ids to their defining row.

  Friend/forward declarations spell the same qualified name as the
  definition — same symbol_id, same USR hash, different row — and
  disambiguate_overloads would then hand the bare id to the
  lexically-first file (abseil: the ``friend class absl::Mutex`` in
  per_thread_sem.h beat mutex.h's real definition). The walk flagged
  the defining rows in ``def_keys``; rows are grouped by
  (symbol_id, ast_hash) so genuinely distinct overloads (different
  USRs) stay separate and keep their overload numbering.

  Rows of a group win in this order: walked definition (def_keys),
  ``has_body``, then lexically-first. Deterministic output order:
  (relative_path, symbol_id, start_line).
  """
  if not def_keys:
    return symbols
  def_rows = set(def_keys)
  groups = {}
  for symbol in symbols:
    groups.setdefault((symbol.symbol_id, symbol.ast_hash), []).append(symbol)
  out = []
  for rows in groups.values():
    if len(rows) == 1:
      out.append(rows[0])
      continue
    ordered = sorted(rows,
                     key=lambda s: (
                         (s.symbol_id, s.relative_path, s.start_line) not in def_rows,
                         not s.has_body,
                         s.relative_path,
                         s.start_line,
                     ))
    out.append(ordered[0])
  return sorted(out, key=lambda s: (s.relative_path, s.symbol_id, s.start_line))


def _read_events(events_path):
  """Read persisted resolve events: one tab-separated triple per line.

  Lines that do not carry the full triple are skipped: this file is
  the reload commit marker, and a torn legacy write (pre-atomicity)
  must degrade to a partial-but-valid event set instead of raising or
  mis-routing the resolved path.
  """
  with open(events_path, encoding="utf-8") as handle:
    for line in handle:
      parts = line.rstrip("\n").split("\t")
      if len(parts) < 3:
        continue
      spelling, includer, resolved = parts[0], parts[1], parts[2]
      yield spelling, includer, (resolved if resolved else None)


def _write_atomic(path, text, prefix=".tmp-"):
  """Write text atomically: same-dir tmp + fsync + os.replace.

  Readers sharing the directory see either the old or the complete
  new file, never a torn one; concurrent writers replacing the same
  path with identical content are safe (last-writer-wins).
  """
  fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path), prefix=prefix)
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
      handle.write(text)
      handle.flush()
      os.fsync(handle.fileno())
    os.replace(tmp_path, path)
  except BaseException:
    try:
      os.unlink(tmp_path)
    except OSError:
      pass
    raise


def _write_events(events_path, events):
  """Persist resolve events atomically (the reload commit marker).

  The file doubles as the reload commit marker, so it must never be
  visible under its final name in a half-written state: a killed child
  between truncate and flush would otherwise leave a truncated events
  file that a later reload accepts as complete. Concurrent sessions
  replacing the same path with identical content are safe.
  """
  payload = "".join("\t".join([
      event.spelling or "",
      event.includer or "",
      event.resolved_path or "",
  ]) + "\n" for event in events)
  _write_atomic(events_path, payload, prefix=".events-")


def _read_def_keys(def_keys_path):
  """Read persisted definition-preference keys (see _write_def_keys)."""
  keys = set()
  with open(def_keys_path, encoding="utf-8") as handle:
    for line in handle:
      symbol_id, rel, span = line.rstrip("\n").split("\t")
      keys.add((symbol_id, rel, int(span)))
  return keys


def _write_def_keys(def_keys_path, def_keys):
  """Persist definition-preference keys atomically (one key per line).

  ``def_keys`` are written only after the events file, and the reload
  path requires BOTH files before trusting the ASTs: a torn write of
  this file alone degrades the next run to a full re-parse, never to a
  replay without the fold signal.
  """
  payload = "".join(
      f"{symbol_id}\t{rel}\t{span}\n" for symbol_id, rel, span in sorted(def_keys))
  _write_atomic(def_keys_path, payload, prefix=".defkeys-")
