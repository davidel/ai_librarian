"""AST-replay cache for the single-session libclang path.

Parses are expensive and packages change rarely, so each session
persists its walked symbols and resolve events next to the ASTs and
replays them on the next run (fingerprinted by clang version, plan,
and flags — a flag edit re-parses, never replays). The events and
def-keys files are written atomically AFTER the AST: the reload path
requires both before trusting the replay, so a torn write degrades to
a re-parse, never to a replay without the fold signal.
"""

import hashlib
import os
import re
import tempfile
import uuid

from ai_librarian.parsing.proto import ResolveEvent

#: Matches the quoted spelling in clang's unresolved-include
#: diagnostics: ``'nope_missing_zzz.h' file not found``.
_UNRESOLVED_RE = re.compile(r"'([^']+)'\s+file not found")

#: Splitter for aggregate wrapper member lists (see clang_plan).
_BATCH_SEP = "+"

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
  # The TU's own includer(s) always scan: a preprocessing-eliminated
  # include leaves no record at all, so sources with records alone
  # would never be scanned and the elimination would be invisible.
  sources = dict(targets_by_source)
  if includer_rel not in sources:
    members = includer_rel.split(_BATCH_SEP)
    for member in members:
      if member in text_by_rel:
        sources.setdefault(member, set())
  for source, targets in sources.items():
    text = text_by_rel.get(source)
    if text is None and _BATCH_SEP in source:
      # Batch wrapper: the TU's own source is the joined member
      # list, whose text is the wrapper's include lines — useless
      # for directive scans. The members' texts (read by the caller)
      # carry the real directives; scan each member against the
      # wrapper's record targets.
      for member in source.split(_BATCH_SEP):
        member_text = text_by_rel.get(member)
        if member_text is None:
          continue
        events.extend(
            _scan_events(member_text, member, targets, package_root, text_by_rel))
      continue
    if text is None:
      continue
    events.extend(_scan_events(text, source, targets, package_root, text_by_rel))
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
        ResolveEvent(spelling=_written_spelling(match.group(1), source, text_by_rel),
                     includer=source,
                     resolved_path=None,
                     diagnosed=True))
  return events


def _scan_events(text, source, targets, package_root, text_by_rel):
  """Events for one file's directives against a TU's record targets."""
  events = []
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
  return events


def _written_spelling(bare, includer_rel, text_by_rel):
  """Written spelling for a diagnostic's bare spelling.

  Diagnostics quote only the bare path (``'ghost/missing.h'``), so
  the written form is recovered from the includer's own directive
  scan: a directive whose body equals the bare path supplies its
  brackets. No matching directive (macro-generated include) keeps
  the bare spelling — no better evidence exists.
  """
  text = text_by_rel.get(includer_rel)
  if text:
    for _line, raw, _is_angle in _directive_scan(text):
      if raw[1:-1] == bare:
        return raw
  return bare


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
  # Event-evidence version: the diagnosed flag changed what an
  # unresolved event means, so pre-flag replays must not satisfy
  # the gate's clang-authority tolerance.
  blob = "|".join([
      os.path.realpath(package_root), version, "|".join(covering_plan),
      repr(flag_groups or ()), "events-diagnosed-v1"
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

  A group carrying TWO OR MORE walked definitions in DIFFERENT files is
  not a declaration/definition pair: same-qualified-name definitions in
  separate TUs are distinct entities libclang's USR cannot tell apart
  (every standalone tool defines ``::main``; static/internal-linkage
  helpers collide the same way). Folding those would drop real symbol
  coordinates and misreport the losing file as zero-symbol, so all
  defining rows are kept — the id suffixing for same-name entries is
  disambiguate_overloads' job downstream. Decl rows in such a group are
  still dropped: they spell the same name and their definition is now
  one of the kept rows.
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
    defining = [
        s for s in rows if (s.symbol_id, s.relative_path, s.start_line) in def_rows
    ]
    def_files = {s.relative_path for s in defining}
    if len(defining) > 1 and len(def_files) > 1:
      out.extend(defining)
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
      diagnosed = len(parts) > 3 and parts[3] == "1"
      yield spelling, includer, (resolved if resolved else None), diagnosed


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
      "1" if getattr(event, "diagnosed", False) else "0",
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
