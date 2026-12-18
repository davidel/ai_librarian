"""Cursor walk for the single-session libclang path.

Maps libclang cursors to ExtractedSymbol records, attributing each by
``cursor.location.file`` (realpath'd to match the per-file backend's
rule) instead of one TU per file. Shares the KIND_MAP / SKIP_KINDS /
qualified_name / usr_hash tables with the per-file backend so both
walks emit identical shapes.
"""

import os

from ai_librarian.parsing.cpp.clang_ng_backend import (
    KIND_MAP,
    SKIP_KINDS,
    _directive_text,
    _extent_text,
    collect_calls,
    is_function_local,
    leading_comments_for,
    qualified_name,
    usr_hash,
)
from ai_librarian.parsing.cpp.clang_plan import _WRAPPER_PREFIX


def walk_symbols(cursor,
                 out,
                 seen_ids,
                 package_root,
                 def_keys=None,
                 comments_by_file=()):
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
  # ``comments_by_file`` is the caller's per-TU COMMENT-token index
  # (see ``clang_ng_backend.comment_index``), keyed by realpath so
  # in-package files resolve exactly as cursors do.
  # Explicit stack, not ``walk_preorder``: package closures nest
  # template instantiations deep enough to overflow Python's recursion
  # limit through fresh closures — the failed ctypes visitor callback
  # silently drops the subtree it was visiting.
  # realpath memo: a 346k-cursor TU repeats a handful of file names
  # (headers + instantiations), and an os.path.realpath syscall per
  # cursor was the dominant walk cost (measured ~17µs/cursor before
  # memoization). Keyed by the raw location name; the mapping is pure.
  realpath_memo = {}
  stack = [cursor]
  while stack:
    c = stack.pop()
    _walk_one(c, out, seen_ids, package_root, def_keys, comments_by_file, realpath_memo)
    stack.extend(reversed(list(c.get_children())))


def _walk_one(c,
              out,
              seen_ids,
              package_root,
              def_keys=None,
              comments_by_file=(),
              realpath_memo=None):
  """Map one cursor into ExtractedSymbol (backend-walk semantics)."""
  from ai_librarian.models import ExtractedSymbol

  kind = c.kind.name
  if kind in SKIP_KINDS:
    return
  if kind == "VAR_DECL" and is_function_local(c):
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
  if realpath_memo is None:
    real = os.path.realpath(loc.name)
  else:
    real = realpath_memo.get(loc.name)
    if real is None:
      real = os.path.realpath(loc.name)
      realpath_memo[loc.name] = real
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
  # clang line numbers are 1-based already (unlike tree-sitter's
  # 0-based points) — no offset here.
  start = c.extent.start.line
  end = c.extent.end.line
  # Full-declaration signature (``constexpr double kPi = 3.14159;``
  # instead of just ``kPi``): slice the tokens the cursor covers.
  # Macro cursors already spell the full directive.
  if kind == "MACRO_DEFINITION":
    # Spelling is the name; the extent carries ``#define NAME value``.
    signature = _directive_text(c, kind)
  else:
    signature = _extent_text(c)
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
          signature=signature,
          relative_path=rel,
          start_line=start,
          end_line=end,
          # Deterministic content hash for clang-sourced symbols: the
          # USR is the semantic identity (rename-in = new symbol).
          ast_hash=usr_hash(c),
          docstring="",
          leading_comments=leading_comments_for(comments_by_file, real,
                                                c.extent.start.line),
          keywords=(),
          calls=body_calls,
          parent_symbol_id=parent_id,
          # Model contract: has_body=False is only meaningful for
          # callables (header decls later defined out of line).
          has_body=(bool(c.is_definition()) if is_callable else True),
      ))
