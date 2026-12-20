"""File-relative import resolution (C++ quote-form includes).

Covers the adapter hook (`resolve_file_relative`) and the gate-stage
bypass that classifies file-relative includes as INTERNAL when the
resolved path is a parsed file in the package.
"""

import unittest

from ai_librarian.parsing.cpp.cpp_adapter import CppAdapter
from ai_librarian.parsing.js.js_adapter import JsAdapter
from ai_librarian.parsing.python.python_adapter import PythonAdapter


class ResolveFileRelativeTest(unittest.TestCase):

  def test_cpp_bare_sibling_resolves_against_including_file(self):
    self.assertEqual(CppAdapter.resolve_file_relative("peer.h", "detail/class.h"),
                     "detail/peer.h")

  def test_cpp_directory_spelling_is_not_file_relative(self):
    self.assertIsNone(CppAdapter.resolve_file_relative("detail/common.h", "cast.h"))

  def test_cpp_bracket_include_is_not_file_relative(self):
    self.assertIsNone(CppAdapter.resolve_file_relative("<Python.h>", "detail/class.h"))

  # C++ fixture layouts never dot-dot out of the workspace; guard
  # against future spellings escaping the workspace root.
  def test_cpp_dot_dot_is_rejected(self):
    self.assertIsNone(CppAdapter.resolve_file_relative("../peer.h", "detail/class.h"))

  def test_cpp_root_level_file_has_no_directory(self):
    self.assertIsNone(CppAdapter.resolve_file_relative("peer.h", "cast.h"))

  def test_python_has_no_file_relative_grammar(self):
    self.assertIsNone(PythonAdapter.resolve_file_relative("mod_b", "pkg/mod_a.py"))

  # --- JS: relative specifiers are the file-relative grammar ---

  def test_js_sibling_resolves_against_including_file(self):
    self.assertEqual(JsAdapter.resolve_file_relative("./peer.js", "src/lib/mod.js"),
                     "src/lib/peer")

  def test_js_parent_dir_resolves(self):
    self.assertEqual(JsAdapter.resolve_file_relative("../peer.js", "src/lib/mod.js"),
                     "src/peer")

  def test_js_index_collapses_to_directory(self):
    self.assertEqual(JsAdapter.resolve_file_relative("./lib/index.js", "src/main.js"),
                     "src/lib")

  def test_js_bare_specifier_is_not_file_relative(self):
    self.assertIsNone(JsAdapter.resolve_file_relative("lodash", "src/main.js"))

  def test_js_dot_dot_escape_is_rejected(self):
    self.assertIsNone(JsAdapter.resolve_file_relative("../../peer.js", "lib/mod.js"))

  def test_js_root_level_includer_resolves_to_root_relative(self):
    # A root-level includer joins directly onto the package root —
    # unlike C++ (no directory = None), Node's specifier ``./peer.js``
    # IS package-root relative there.
    self.assertEqual(JsAdapter.resolve_file_relative("./peer.js", "main.js"), "peer")


if __name__ == "__main__":
  unittest.main()
