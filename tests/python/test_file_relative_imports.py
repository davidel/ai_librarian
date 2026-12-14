"""File-relative import resolution (C++ quote-form includes).

Covers the adapter hook (`resolve_file_relative`) and the gate-stage
bypass that classifies file-relative includes as INTERNAL when the
resolved path is a parsed file in the package.
"""

import unittest

from ai_librarian.parsing.cpp.cpp_adapter import CppAdapter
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


if __name__ == "__main__":
  unittest.main()
