"""libclang-ng-backed semantic extraction fallback for C++.

Route here only when the structural (tree-sitter) C++ parse is
suspect: macro-heavy headers (``FMT_BEGIN_NAMESPACE``-style
namespace-opening macros) mis-parse into ERROR or bogus nodes and lose
all namespace context — the preprocessor is the only honest fix. A
real Clang frontend resolves macros semantically, so qualified names
are correct by construction.

Design notes:
  * **Wrapper TU**: libclang cannot load a bare header as a
    translation unit (it's not a TU without a compilation entry);
    files are parsed through a one-line ``#include "..."`` wrapper
    into a virtual file, pointed at the real content via
    ``unsaved_files``.
  * **Fail-safe**: any load/parse/extraction failure raises
    `ClangUnavailable` so the adapter can fall back to the structural
    result (today's behavior) instead of failing the pipeline.
  * **Determinism**: same content -> same cursor walk -> same symbol
    list. `ClangUnavailable` is cached so repeated routing probes stay
    cheap.
  * **Single Index instance**: cindex TUs are not thread-safe; the
    pipeline's worker threads share nothing here, so one module-level
    Index guarded by a lock is enough (parse is the hot path, and it
    is serialized under the lock).
"""

import os
import re
import threading

__all__ = ["ClangUnavailable", "extract_with_clang", "shared_index"]

_LIBCLANG_FAILED = False
# Re-entrant: `_index()` is reached *through* `extract_with_clang`'s
# critical section (the package-root swap must cover the whole walk).
_LIBCLANG_LOCK = threading.RLock()
_INDEX = None
_PACKAGE_ROOT = "."


class ClangUnavailable(Exception):
  """libclang can't be used for this file (missing lib, parse fatal)."""


def _index():
  """Lazily create the shared Index; raises ClangUnavailable once."""
  global _INDEX, _LIBCLANG_FAILED
  if _INDEX is not None:
    return _INDEX
  if _LIBCLANG_FAILED:
    raise ClangUnavailable("libclang failed earlier in this process")
  with _LIBCLANG_LOCK:
    if _INDEX is None:
      try:
        from clang import cindex
      except ImportError as exc:
        _LIBCLANG_FAILED = True
        raise ClangUnavailable("clang bindings not installed") from exc
      try:
        cindex.Config.set_library_file(_library_path())
      except Exception as exc:  # pragma: no cover - environment probe
        _LIBCLANG_FAILED = True
        raise ClangUnavailable(f"libclang library not found: {exc}") from exc
      _INDEX = cindex.Index.create()
  return _INDEX


def _library_path():
  """Locate the bundled static libclang shared object of libclang-ng."""
  import clang
  root = os.path.dirname(os.path.dirname(os.path.abspath(clang.__file__)))
  candidate = os.path.join(root, "clang", "native", "libclang.so")
  if os.path.exists(candidate):
    return candidate
  raise ClangUnavailable(f"no bundled libclang.so at {candidate}")


# -- TU parse and cursor walk ------------------------------------------------


def shared_index():
  """The one configured libclang Index (public: session + backend share).

  libclang permits exactly one ``Config.set_library_file`` per process
  — a second call poisons the already-loaded library — so every
  consumer must route through this configurator instead of
  configuring its own Index.
  """
  return _index()


def _parse(tu_path, wrapper_name, content, include_root=None):
  """Build a wrapper-TU for one header; returns the clang TranslationUnit."""
  from clang import cindex

  wrapper = f'#include "{tu_path}"\n'
  try:
    return _index().parse(
        wrapper_name,
        args=[
            "-std=c++17",
            f"-I{os.path.dirname(tu_path) or '.'}",
            # Angle-bracket includes (`<nlohmann/detail/...>`) resolve
            # against the package root, not the file's own directory;
            # without this the wrapper TU misses the include chain
            # that carries the macro definitions opening the
            # namespaces, and every symbol loses its prefix.
            f"-I{include_root or os.path.dirname(tu_path) or '.'}",
        ],
        unsaved_files=[(wrapper_name, wrapper), (tu_path, content)],
        # KEEP_GOING: fmt-style headers have recoverable diags; a hard
        # fatal would abort symbol extraction entirely.
        # SKIP_FUNCTION_BODIES: speed — bodies are re-walked lazily.
        options=cindex.TranslationUnit.PARSE_SKIP_FUNCTION_BODIES,
    )
  except cindex.TranslationUnitLoadError as exc:
    raise ClangUnavailable(f"TU load failed for {tu_path}: {exc}") from exc


_KIND_MAP = {
    "CLASS_DECL": ("class", True),
    "STRUCT_DECL": ("struct", True),
    "CLASS_TEMPLATE": ("struct", True),
    "FUNCTION_DECL": ("function", True),
    "CXX_METHOD": ("method", True),
    "FUNCTION_TEMPLATE": ("function", True),
    "VAR_DECL": ("global", False),
    "TYPEDEF_DECL": ("global", False),
    "NAMESPACE_ALIAS": ("global", False),
    "TYPE_ALIAS_DECL": ("global", False),
}
# Kinds that only qualify parents; never emitted as their own symbol.
_SKIP_KINDS = {"NAMESPACE", "TRANSLATION_UNIT", "USING_DECL"}


def _qualified_name(cursor):
  """Semantic-parent chain up to the TU, skipping inline namespaces.

  The walk stops at TRANSLATION_UNIT: crossing it would prefix the
  wrapper filename into every name.
  """
  parts = []
  cur = cursor
  while cur is not None and cur.kind.name != "TRANSLATION_UNIT":
    if cur.kind.name == "NAMESPACE" and _inline_namespace(cur):
      cur = cur.semantic_parent
      continue
    parts.append(cur.spelling)
    cur = cur.semantic_parent
  return "::".join(reversed(parts))


def _inline_namespace(cursor):
  """True when a NAMESPACE cursor carries an ``inline`` specifier.

  Uses the stable C API (``clang_Cursor_isInlineNamespace``, LLVM >= 13)
  via ctypes: the Python bindings don't expose it, and the token-text
  fallback misfires on macro-expanded namespace opens, where the token
  stream isn't attributed to the cursor.
  """
  import ctypes

  from clang import cindex

  lib = cindex.conf.lib
  fn = lib.clang_Cursor_isInlineNamespace
  fn.restype = ctypes.c_int
  fn.argtypes = [cindex.Cursor]  # Cursor IS the CXCursor struct
  return bool(fn(cursor))


def _walk(cursor, out, file_path, source_bytes, package_root):
  """Pre-order extraction: map clang cursors into ExtractedSymbol.

  The pre-order walk carries a ``seen_ids`` map from class cursors to
  their emitted symbol ids so that `CXX_METHOD` members (kind
  ``method``) can set the store-mandated ``parent_symbol_id``.
  """
  seen_ids = {}
  for c in cursor.walk_preorder():
    kind = c.kind.name
    if kind in _SKIP_KINDS:
      continue
    mapped = _KIND_MAP.get(kind)
    if mapped is None:
      continue
    ckind, _ = mapped
    # Only symbols defined in the target file (wrapper chain re-includes
    # stdlib headers; those decls must not be re-extracted per file).
    loc = c.location.file
    if loc is None or os.path.realpath(loc.name) != os.path.realpath(file_path):
      continue
    # Store contract: paths are package-root-relative.
    rel = os.path.relpath(loc.name, _PACKAGE_ROOT).replace(os.sep, "/")
    qname = _qualified_name(c)
    if not c.spelling or not qname:
      continue
    # System-library leakage guard: nested members of std templates
    # (e.g. std::iterator_traits::iterator_category) are attributed to
    # the instantiating header by clang, so the file filter alone lets
    # them through. The package's public API never starts with std::.
    if qname.startswith("std::"):
      continue
    parent_ref = c.semantic_parent
    parent_id = None
    if ckind == "method":
      parent_key = (parent_ref.kind.name, str(parent_ref.get_usr()))
      parent_id = seen_ids.get(parent_key)
      if parent_id is None:
        # Parent class was filtered out (e.g. defined in another file in
        # a multi-header chain): the method cannot anchor without it.
        continue
    start = c.extent.start.line + 1
    end = c.extent.end.line + 1
    from ai_librarian.models import ExtractedSymbol

    symbol_id = ExtractedSymbol.make_symbol_id("", qname)
    seen_ids[(kind, str(c.get_usr()))] = symbol_id
    is_callable = ckind in ("function", "method")
    body_calls = ()
    if is_callable and c.is_definition():
      body_calls = _collect_calls(c)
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
            # USR is the semantic identity (rename-in = new symbol), which
            # tree-sitter's AST serialization can't provide here.
            ast_hash=_usr_hash(c),
            docstring="",
            keywords=(),
            calls=body_calls,
            parent_symbol_id=parent_id,
            # Model contract: has_body=False is only meaningful for
            # callables (header decls later defined out of line).
            has_body=(bool(c.is_definition()) if is_callable else True),
        ))
  del source_bytes, package_root  # reserved for future span refinement


def _collect_calls(cursor):
  """Call sites inside one callable's body, read off the clang AST.

  One CallEdge per call expression (the CALL_EXPR family) with the
  referenced declaration's spelling as the callee name; dependent
  calls (``referenced`` is None, uninstantiated templates) fall back
  to the expression spelling. All sites are kept as evidence —
  resolution and package filtering happen in the graph stage, matching
  the structural backend's contract.
  """
  from clang import cindex

  from ai_librarian.models import CallEdge

  # libclang reports member/operator/constructor calls as CALL_EXPR.
  kinds = {cindex.CursorKind.CALL_EXPR}
  edges = []
  for child in cursor.walk_preorder():
    if child.kind not in kinds:
      continue
    ref = child.referenced
    name = ref.spelling if ref is not None and ref.spelling else child.spelling
    if not name:
      # Dependent template calls (``eval<eval_statements>(expr)``)
      # carry an empty spelling AND no referenced decl: the callee
      # name is the expression's first token (never a bare paren).
      for token in child.get_tokens():
        if token.spelling and token.spelling not in ("(",):
          name = token.spelling
          break
    if not name:
      continue
    edges.append(CallEdge(callee_name=name, call_kind="plain"))
  return tuple(edges)


def _usr_hash(cursor):
  """Deterministic hash over the cursor's USR (semantic identity)."""
  import hashlib

  usr = str(cursor.get_usr())
  if not usr:
    usr = f"{cursor.kind.name}:{cursor.spelling}:{cursor.extent.start.line}"
  return hashlib.sha256(usr.encode("utf-8")).hexdigest()


def extract_with_clang(file_path, content, package_root=None):
  """Extract symbols from one C++ header via libclang (wrapper TU).

  Args:
    file_path: Package-root-relative path (or absolute when the
      caller passes ``package_root``).
    content: Source text of the header.
    package_root: Absolute package root for relative-path mapping.

  Returns:
    ParseResult with ``backend="libclang"``.

  Raises:
    ClangUnavailable: lib missing, TU fatal, or extraction failure.
  """
  real = os.path.realpath(file_path)
  if not os.path.exists(real):
    raise ClangUnavailable(f"file vanished: {file_path}")
  root = os.path.realpath(package_root) if package_root else os.path.dirname(real)
  global _PACKAGE_ROOT
  with _LIBCLANG_LOCK:
    prev = _PACKAGE_ROOT
    _PACKAGE_ROOT = root
    try:
      source_bytes = content.encode("utf-8")
      tu = _parse(real, _wrapper_name(real), content, include_root=root)
      symbols = []
      _walk(tu.cursor, symbols, real, source_bytes, root)
      imports = _scan_imports(content)
    finally:
      _PACKAGE_ROOT = prev
  return _make_result(symbols, imports)


def _wrapper_name(real_path):
  import hashlib

  digest = hashlib.sha1(real_path.encode("utf-8")).hexdigest()[:12]
  return f"__ai_librarian_wrapper_{digest}.cpp"


def _scan_imports(content):
  """Extract raw ``#include`` spellings with the same split the
  structural adapter uses: ``<...>`` kept verbatim as system includes,
  ``"..."`` stripped to a bare relative path as local wiring.

  A text scan rather than TU references: clang's include records need a
  detailed preprocessing record flag to exist at all, and their
  resolved target basenames can differ from the written spelling
  (``<cstdio>`` resolves to ``stdio.h`` on glibc) — the import gate
  requires the *written* form.
  """
  from ai_librarian.models import ModuleImports

  system, local = [], []
  for line in content.splitlines():
    stripped = line.strip()
    if not stripped.startswith("#"):
      continue
    body = stripped[1:].lstrip()
    if not body.startswith("include"):
      continue
    rest = body[len("include"):]
    # Directive argument may carry a trailing comment
    # (``#include <fstream>  // std::filebuf``).
    match = re.match(r'(<[^>]+>|"[^"\n]+")', rest.strip())
    if match is None:
      continue
    spelling = match.group(1)
    if spelling.startswith("<"):
      system.append(spelling)
    else:
      local.append(spelling[1:-1])
  return ModuleImports.build(imports={"cpp_system": system, "cpp_local": local})


def _make_result(symbols, imports):
  from ai_librarian.parsing.base import ModuleHeader, ParseResult

  return ParseResult(symbols=symbols,
                     module_imports=imports,
                     module_header=ModuleHeader(),
                     backend="libclang")
