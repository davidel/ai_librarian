"""Single-session libclang extraction for one package (R3 Phase A).

The R3 native extraction path. Instead of parsing every file through
its own libclang translation unit — O(files x closure), because every
wrapper TU re-preprocesses the same headers (~12 min for abseil-cpp) —
a **session** parses a small covering set of TUs once and attributes
each cursor to the file that defines it (``cursor.location.file``):
one parse serves the whole closure. Measured on abseil-cpp: 14.0s for
the entire closure (19,135 closure cursors / 5,106 unique symbols /
154 attributed files).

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
from collections import namedtuple

from ai_librarian.parsing.clang_ng_backend import (
    KIND_MAP,
    SKIP_KINDS,
    ClangBackend,
    ClangUnavailable,
    collect_calls,
    qualified_name,
    usr_hash,
)

ParseOutcome = namedtuple(
    "ParseOutcome",
    [
        "symbols", "resolve_events", "imports_by_file", "parse_time_s", "backend",
        "tus_parsed", "files_covered"
    ],
)
ResolveEvent = namedtuple("ResolveEvent", ["spelling", "includer", "resolved_path"])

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

  def parse_package(self, package_root, files=None, texts_by_rel=None, cache_dir=None):
    """Single-session extraction over the package closure.

    Args:
      package_root: Absolute include root for every wrapper TU.
      files: Explicit package-relative file list to cover. When omitted
        the session walks ``package_root`` for C++ sources itself
        (headers and translation units — a ``.cpp`` is itself an
        includer whose unresolved spellings are verdict evidence).
      texts_by_rel: Optional ``{rel_path: source text}`` snapshot from
        the structural pass (every package file was read exactly once);
        drives the include-graph umbrella scan without re-reading disk.
        When omitted the session falls back to reading each candidate
        file itself (standalone callers).
      cache_dir: Optional directory for the AST persistence cache.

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

    with self.backend.session_lock():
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
      plan_key = _cache_key(root, plan, cache_dir)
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
      try:
        symbols, events = [], []
        covered = set()
        seen_events = set()
        tus_parsed = 0
        if ast_dir and os.path.exists(events_path):
          # Reload path: the persisted events side file already carries
          # the full extraction of the SAME covering plan; symbols reload
          # from the per-batch ASTs. When the ASTs are missing or stale
          # (a crash between event and AST writes), fall through to the
          # full parse. Written spellings are re-derived above, so the
          # reload outcome is complete without touching the ASTs.
          if self._reload_cached(ast_dir, symbols, events, root):
            return ParseOutcome(
                symbols=_dedup(symbols),
                resolve_events=events,
                imports_by_file={
                    rel: sorted(spells) for rel, spells in imports_by_file.items()
                },
                parse_time_s=time.monotonic() - started,
                backend="clang-session",
                tus_parsed=0,
                files_covered=len(rel_files))
        for batch in _batches(plan, covered, chunk=_BATCH_SIZE):
          # One aggregate wrapper TU for up to _BATCH_SIZE uncovered
          # files: a single parse pre-processes the shared closure once
          # for the whole batch (the R3 cost win vs per-file wrapper TUs,
          # which re-preprocessed the closure 173x on abseil).
          includer_rel = _BATCH_SEP.join(batch)
          wrapper_source = "".join(f'#include "{rel}"\n' for rel in batch)
          wrapper_name = _wrapper_name(includer_rel)
          wrapper_path = os.path.join(work_dir, wrapper_name)
          with open(wrapper_path, "w", encoding="utf-8") as handle:
            handle.write(wrapper_source)
          tu = self._parse_wrapper(
              index,
              wrapper_path,
              [
                  "-x",
                  "c++",
                  "-std=c++17",
                  f"-I{root}",
                  # Workspaces named like include roots (pybind11's
                  # ``include/pybind11``) resolve their own
                  # ``<pybind11/...>`` spellings one level up — the per-file
                  # backend already parses against the parent dir, so the
                  # session adds ``-I{parent}`` too. Parent-of-root is not
                  # on the search path for any OTHER package (no
                  # cross-package leakage) — self-includes are the only
                  # spellings that can hit it.
                  f"-I{os.path.dirname(root)}",
                  # Unresolved-include diagnostics must survive semantic
                  # noise in the closure: clang's default error limit
                  # aborts the parse before it ever reports them.
                  "-ferror-limit=0"
              ])
          tus_parsed += 1
          fatal = any(d.severity >= cindex.Diagnostic.Error
                      for d in tu.diagnostics
                      if d.location.file is None)
          if fatal and not tu.cursor:
            continue  # wrapper TU never loaded: try the next batch
          seen_ids = {}
          before = len(symbols)
          walk_symbols(tu.cursor, symbols, seen_ids, root)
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
              tu.save(os.path.join(ast_dir, f"batch-{tus_parsed}.ast"))
            except Exception:  # pragma: no cover - cache is best-effort
              pass
          if len(covered) >= len(rel_files):
            break
        if not symbols and not events:
          raise ClangUnavailable(f"session parse produced nothing: {root}")
        if ast_dir:
          try:
            _write_events(events_path, events)
          except Exception:  # pragma: no cover - cache is best-effort
            pass
        return ParseOutcome(
            symbols=_dedup(symbols),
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


def _wrapper_name(rel_path):
  """Deterministic wrapper filename for one package-relative file."""
  digest = hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:12]
  return f"__ai_librarian_session_{digest}.cpp"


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


def walk_symbols(cursor, out, seen_ids, package_root):
  """Pre-order extraction with multi-file attribution.

  Backend-walk semantics: the same ``_KIND_MAP`` / ``_SKIP_KINDS`` /
  ``qualified_name`` / ``usr_hash`` tables as
  ``ClangBackend.walk_symbols``; the per-file filter is replaced by
  attribution to the *defining* file, mapped package-root-relative.
  Cursors outside the package root contribute no symbols — the same
  exclusion the backend's file filter applied.
  """
  # Explicit stack, not ``walk_preorder``: package closures nest
  # template instantiations deep enough to overflow Python's recursion
  # limit through nested generators — and the failed ctypes visitor
  # callback silently drops the subtree it was visiting.
  stack = [cursor]
  while stack:
    c = stack.pop()
    _walk_one(c, out, seen_ids, package_root)
    stack.extend(reversed(list(c.get_children())))


def _walk_one(c, out, seen_ids, package_root):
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
  rel = os.path.relpath(loc.name, package_root).replace(os.sep, "/")
  if rel.startswith(".."):
    return
  qname = qualified_name(c)
  if not c.spelling or not qname:
    return
  # System-library leakage guard (backend rule): nested members of
  # std templates are attributed to the instantiating header.
  if qname.startswith("std::"):
    return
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


def _cache_key(package_root, covering_plan, cache_dir):
  """AST-cache filename stem: clang version + plan fingerprint."""
  import clang

  version = getattr(clang, "__version__", "unknown")
  blob = "|".join([os.path.realpath(package_root), version, "|".join(covering_plan)])
  return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _dedup(symbols):
  """Collapse the same cursor seen through several wrapper closures.

  Records are identical per (symbol_id, file, span); a later parse may
  upgrade a declaration to a definition, so prefer ``has_body``.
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


def _read_events(events_path):
  """Read persisted resolve events: one tab-separated triple per line."""
  with open(events_path, encoding="utf-8") as handle:
    for line in handle:
      spelling, includer, resolved = line.rstrip("\n").split("\t")
      yield spelling, includer, (resolved if resolved else None)


def _write_events(events_path, events):
  """Persist resolve events next to the AST (reload-side file)."""
  with open(events_path, "w", encoding="utf-8") as handle:
    for event in events:
      handle.write("\t".join([
          event.spelling or "",
          event.includer or "",
          event.resolved_path or "",
      ]) + "\n")
