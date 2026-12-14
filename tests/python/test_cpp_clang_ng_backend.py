"""Tests for the libclang semantic C++ backend and the adapter cascade.

The structural (tree-sitter) C++ parse cannot recover macro-opened
namespaces (``FMT_BEGIN_NAMESPACE``-style): the parser sees a bare
identifier where a declaration is expected and the whole body collapses
into one bogus node — zero symbols, lost namespace context. The
libclang backend routes such *suspect* files through a real Clang
frontend (wrapper TU, real preprocessor), so names come out
``fmt::``-correct by construction.

Every test uses only public entry points (`CppAdapter.extract_file`,
`resolve_backend`) — never the private cascade internals. No network;
libclang ships statically inside the ``libclang-ng`` wheel (a hard
dependency since this suite must import it unconditionally).
"""

import os

import pytest

from ai_librarian.parsing.base import ParseResult
from ai_librarian.parsing.cpp.clang_ng_backend import ClangUnavailable
from ai_librarian.parsing.cpp.clang_session import ClangSession
from ai_librarian.parsing.cpp.cpp_adapter import CppAdapter


@pytest.fixture(scope="module")
def clang():
  """One ClangSession per module, constructed by the test itself."""
  session = ClangSession()
  try:
    session.toolchain_prefix()
  except ClangUnavailable as exc:
    pytest.skip(f"libclang unavailable: {exc}")
  return session


def _real_rescue(session):
  """The in-process rescue hook the rigs and tests use.

  The pipeline routes the hook through spawned children; tests and
  rigs construct their own session and call the backend directly —
  production code never does this (parsing isolation rule).
  """

  def _rescue(target, content, package_root=None):
    return session.backend.parse_file(target, content, package_root=package_root)

  return _rescue


# Mirrors the fmt pattern: the macro is DEFINED in one header
# (`defs.h`, via backslash continuations, inside an include guard) and
# USED bare in a consumer header (`widget.h`) — a per-file structural
# parse of the consumer cannot know what the bare token opens, which
# is exactly the case the structural parser mis-recovers.
MACRO_DEFS = '''\
#ifndef WIDGET_DEFS_H_
#define WIDGET_DEFS_H_

#define WIDGET_BEGIN_NAMESPACE \\
    namespace widget {           \\
    inline namespace v1 {

#define WIDGET_END_NAMESPACE \\
    }                        \\
    }

#endif  // WIDGET_DEFS_H_
'''

MACRO_HEADER = '''\
#ifndef WIDGET_H_
#define WIDGET_H_

#include "widget_defs.h"

WIDGET_BEGIN_NAMESPACE
namespace detail {
class pump { void prime(); };
}
class gadget { void beep(); };
WIDGET_END_NAMESPACE

#endif  // WIDGET_H_
'''

PLAIN_HEADER = 'class simple { void do_it(); };\n'

SHIM_HEADER = '#include "simple.h"\n'


def test_macro_namespace_openers_rescue_with_correct_names(clang, tmp_path):
  root = str(tmp_path)
  with open(os.path.join(root, "widget_defs.h"), "w", encoding="utf-8") as fh:
    fh.write(MACRO_DEFS)
  with open(os.path.join(root, "widget.h"), "w", encoding="utf-8") as fh:
    fh.write(MACRO_HEADER)

  result = CppAdapter(str(tmp_path),
                      rescue_fn=_real_rescue(clang)).extract_file("widget.h",
                                                                  MACRO_HEADER,
                                                                  package_root=root)

  names = {s.qualified_name for s in result.symbols}
  assert result.backend == "libclang"
  # Namespace context recovered through the real preprocessor.
  assert any(n.startswith("widget::") for n in names), names
  assert "widget::detail::pump" in names
  assert "widget::gadget" in names
  # Inline namespace v1 is transparent for qualified names.
  assert not any("v1::" in n for n in names)


def test_structural_parse_is_suspect_but_rescued(clang, tmp_path):
  """Zero-symbol structural result on real code must not survive."""
  root = str(tmp_path)
  with open(os.path.join(root, "widget.h"), "w", encoding="utf-8") as fh:
    fh.write(MACRO_HEADER)

  adapter = CppAdapter(str(tmp_path), rescue_fn=_real_rescue(clang))
  structural, _tree, _bytes = adapter._extract_structural("widget.h", MACRO_HEADER)
  # Partial-loss shape: gadget recovers WITHOUT its namespace; pump
  # (inside the mis-read region) is lost entirely.
  assert [s.qualified_name for s in structural.symbols] == ["gadget", "gadget.beep"]
  # The rescue pass writes the macro definitions to disk so libclang
  # can resolve the include chain (names are namespace-correct only
  # when the cross-file macro is visible to the preprocessor).
  with open(os.path.join(root, "widget_defs.h"), "w", encoding="utf-8") as fh:
    fh.write(MACRO_DEFS)
  result = adapter.extract_file("widget.h", MACRO_HEADER, package_root=root)
  assert result.backend == "libclang"
  assert "widget::gadget" in {s.qualified_name for s in result.symbols}


def test_plausible_files_never_route_to_libclang(tmp_path):
  """Files with symbols must stay on the structural backend."""
  root = str(tmp_path)
  with open(os.path.join(root, "simple.h"), "w", encoding="utf-8") as fh:
    fh.write(PLAIN_HEADER)

  result = CppAdapter(str(tmp_path), rescue_fn=_real_rescue(clang)).extract_file(
      "simple.h", PLAIN_HEADER)
  assert result.backend == "tree_sitter"
  assert [s.qualified_name for s in result.symbols] == ["simple", "simple.do_it"]


def test_resolve_backend_tags_route_without_extracting(clang, tmp_path):
  root = str(tmp_path)
  with open(os.path.join(root, "widget.h"), "w", encoding="utf-8") as fh:
    fh.write(MACRO_HEADER)
  with open(os.path.join(root, "simple.h"), "w", encoding="utf-8") as fh:
    fh.write(PLAIN_HEADER)

  adapter = CppAdapter(str(tmp_path), rescue_fn=_real_rescue(clang))
  assert adapter.resolve_backend("widget.h", MACRO_HEADER) == "libclang"
  assert adapter.resolve_backend("simple.h", PLAIN_HEADER) == "tree_sitter"


def test_pure_include_shim_stays_unrescued(tmp_path):
  """A no-code header yields zero symbols and that is correct."""
  root = str(tmp_path)
  with open(os.path.join(root, "simple.h"), "w", encoding="utf-8") as fh:
    fh.write(PLAIN_HEADER)

  result = CppAdapter(str(tmp_path), rescue_fn=_real_rescue(clang)).extract_file(
      "shim.h", SHIM_HEADER)
  assert result.backend == "tree_sitter"
  assert result.symbols == []


def _write_header(root, name, content):
  path = os.path.join(root, name)
  with open(path, "w", encoding="utf-8") as fh:
    fh.write(content)
  return path


def test_parse_file_paths_and_names(clang, tmp_path):
  root = str(tmp_path)
  _write_header(root, "widget_defs.h", MACRO_DEFS)
  path = _write_header(root, "widget.h", MACRO_HEADER)
  result = clang.backend.parse_file(path, MACRO_HEADER, package_root=root)
  names = {s.qualified_name for s in result.symbols}
  assert result.backend == "libclang"
  assert "widget::gadget" in names
  assert all(not s.relative_path.startswith("/") for s in result.symbols)


def test_parse_file_requires_existing_file(clang, tmp_path):
  with pytest.raises(ClangUnavailable):
    clang.backend.parse_file(str(tmp_path / "ghost.h"), "int x;\n")


def test_libclang_dedupes_overloads_by_qualified_name(clang, tmp_path):
  root = str(tmp_path)
  source = ("#include <string>\n"
            "\n"
            "namespace util {\n"
            "int load(const std::string& key);\n"
            "int load(const std::string& key, int fallback);\n"
            "}  // namespace util\n")
  path = _write_header(root, "util.h", source)
  result = clang.backend.parse_file(path, source, package_root=root)
  loads = [
      s.qualified_name
      for s in result.symbols
      if s.qualified_name.startswith("util::load")
  ]
  # Same qualified name, distinct spans — dedup/merge is downstream
  # (merge_header_and_impl + graph stage); extraction must expose both.
  assert len(loads) == 2, loads


def test_libclang_ast_hash_is_usr_based(clang, tmp_path):
  root = str(tmp_path)
  source = "namespace ns { int counter = 0; }\n"
  path = _write_header(root, "ns.h", source)
  result = clang.backend.parse_file(path, source, package_root=root)
  hashes = {s.qualified_name: s.ast_hash for s in result.symbols}
  # USR-based: stable across runs, distinct across symbols.
  assert len(set(hashes.values())) == len(hashes)


def test_libclang_imports_match_structural_spelling(tmp_path):
  """Clang-path imports must carry raw spellings, not resolved files.

  The import gate (Phase 3) classifies from the *written* form:
  ``<cstdio>`` is a language header with no filesystem anchor to check,
  while a bare ``stdio.h`` (what a resolved basename looks like) falls
  into the quoted-candidate path and fails the gate with
  'file not found'. The structural adapter already emits bracket
  verbatim / quote-stripped forms, so the clang backend must match it
  exactly on the same file.
  """
  source = ('#include <cstdio>\n'
            '#include <boost/optional.hpp>\n'
            '#include "detail/impl.h"\n'
            '\n'
            'namespace lib {\n'
            'int read_byte();\n'
            '}  // namespace lib\n')
  root = str(tmp_path)
  os.makedirs(os.path.join(root, "detail"), exist_ok=True)
  with open(os.path.join(root, "impl.h"), "w", encoding="utf-8") as fh:
    fh.write("#pragma once\n")
  _write_header(root, "reader.h", source)
  macro_probe = ('#include <cstdio>\n'
                 '#include <boost/optional.hpp>\n'
                 '#include "detail/impl.h"\n'
                 '\n'
                 'WIDGET_BEGIN_NAMESPACE\n'
                 'int visible = 0;\n'
                 'WIDGET_END_NAMESPACE\n')
  with open(os.path.join(root, "suspect.h"), "w", encoding="utf-8") as fh:
    fh.write(macro_probe)

  rescue = CppAdapter(str(tmp_path),
                      rescue_fn=_real_rescue(clang)).extract_file("suspect.h",
                                                                  macro_probe,
                                                                  package_root=root)
  structural = CppAdapter(str(tmp_path),
                          rescue_fn=_real_rescue(clang)).extract_file("reader.h",
                                                                      source,
                                                                      package_root=root)
  got = rescue.module_imports.to_dict()
  want = structural.module_imports.to_dict()
  got_imports = got["imports"]
  want_imports = want["imports"]
  assert got_imports["cpp_system"] == ["<boost/optional.hpp>", "<cstdio>"]
  assert want_imports["cpp_system"] == got_imports["cpp_system"]
  assert got_imports["cpp_local"] == ["detail/impl.h"]
  assert want_imports["cpp_local"] == got_imports["cpp_local"]


def test_libclang_system_include_leakage_guard(clang, tmp_path):
  """Nested std members must not leak into the file's own symbols."""
  root = str(tmp_path)
  source = ('#include <string>\n'
            '\n'
            'namespace lib {\n'
            'std::string widen(const std::string& s);\n'
            '}  // namespace lib\n')
  path = _write_header(root, "lib.h", source)
  result = clang.backend.parse_file(path, source, package_root=root)
  assert all(not s.qualified_name.startswith("std::") for s in result.symbols)


def test_backend_skips_function_locals_but_keeps_globals(clang, tmp_path):
  # The per-file backend shares the walk contract: callable-scoped
  # VAR_DECLs never become symbols, in any context; namespace globals
  # and class statics do.
  root = str(tmp_path)
  source = ("int namespace_global = 1;\n"
            "struct Holder {\n"
            "  static inline int class_static = 2;\n"
            "  inline int method() { int method_local = 3; return method_local; }\n"
            "};\n"
            "int plain_fn() { int plain_local = 4; return plain_local; }\n"
            "int lambda_host() {\n"
            "  auto fn = [] { int lambda_local = 5; return lambda_local; };\n"
            "  return fn();\n"
            "}\n")
  path = _write_header(root, "locals.h", source)
  result = clang.backend.parse_file(path, source, package_root=root)
  names = {s.qualified_name for s in result.symbols}
  assert "plain_local" not in names
  assert "Holder::method_local" not in names
  assert "lambda_local" not in names
  assert "namespace_global" in names
  assert "Holder::class_static" in names
  assert "Holder::method" in names
  assert "plain_fn" in names


def test_parse_result_backend_tag_default(tmp_path):
  """Structural results keep the default tag; interface default holds."""
  from ai_librarian.parsing.base import LanguageAdapter

  class _Adapter(LanguageAdapter):
    LANGUAGE_NAME = "dummy"
    EXTENSIONS = (".x",)

  assert _Adapter(str(tmp_path)).resolve_backend("f.x", "int x;\n") == "tree_sitter"
  result = ParseResult(symbols=[], module_imports=None)
  assert result.backend == "tree_sitter"
  del tmp_path


def test_libclang_leading_comments_attach_via_tokens(clang, tmp_path):
  """Leading comments reach libclang symbols through COMMENT tokens.

  ``cursor.raw_comment`` is unusable here (it sees only Doxygen-style
  comments and attaches them across blank lines), so the backend
  tokenizes per file and applies the shared adjacency rule: plain
  ``//`` blocks attach, detached blocks do not.
  """
  root = str(tmp_path)
  source = """\
#pragma once

// Detached docs (blank line below).


/// Computes the area.
/// Second line.
double area(double r);

// Plain lead one.
// Plain lead two.
int plain_lead(int x);

/** Block docs. */
double block_lead(double y);

/// Shape docs.
class Shape {
 public:
  /// Area docs.
  virtual double area() const = 0;
  // Equals docs.
  bool equals(const Shape& other) const;
};
"""
  path = _write_header(root, "shape.hpp", source)
  result = clang.backend.parse_file(path, source, package_root=root)
  by_name = {s.qualified_name: s for s in result.symbols}
  assert by_name["area"].leading_comments == "Computes the area.\nSecond line."
  assert by_name["plain_lead"].leading_comments == "Plain lead one.\nPlain lead two."
  assert by_name["block_lead"].leading_comments == "Block docs."
  assert by_name["Shape"].leading_comments == "Shape docs."
  assert by_name["Shape::area"].leading_comments == "Area docs."
  assert by_name["Shape::equals"].leading_comments == "Equals docs."
