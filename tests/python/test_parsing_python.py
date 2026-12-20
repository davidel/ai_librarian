"""Tests for the Python tree-sitter adapter.

Everything runs offline: sources are strings fed straight to the
adapter, no LLM. Adapters are path-bound (construction requires a
package-root directory), so the helpers below bind one shared empty
temp root per module — empty trees detect no roots, which is exactly
the rootless-naming convention these extraction tests pin.
"""

import pytest

from ai_librarian.models import ExtractedSymbol
from ai_librarian.parsing.language_registry import get_adapter
from ai_librarian.parsing.python.python_adapter import PythonAdapter

from .conftest import parse_one


def _extract(source):
  return parse_one(PythonAdapter, "pkg/mod.py", source)


def _src_adapter(tmp_path):
  """A PythonAdapter bound to a real ``src/pkg`` tree (root ``pkg``)."""
  package = tmp_path / "src" / "pkg"
  package.mkdir(parents=True)
  (package / "mod.py").write_text("def f():\n  return 1\n")
  (package / "__init__.py").write_text("")
  return PythonAdapter(str(tmp_path))


def test_get_adapter_routes_python_files():
  assert get_adapter("a/b/c.py") is PythonAdapter
  assert get_adapter("a/b/c.cpp") is not PythonAdapter
  assert get_adapter("a/b/readme.txt") is None


def test_extract_module_globals_and_header_context():
  source = '''import pandas as pd
import numpy.linalg
from . import sibling

__version__ = "1.2"
logger = logging.getLogger("pkg.mod")
MAX_RETRIES = 1024
A, B = 1, 2
SPEED = 3
LIMIT: int = 4
DECLARED_ONLY: int

__all__ = ["MAX_RETRIES"]

def helper(): pass
'''
  result = _extract(source)
  globals = {s.qualified_name: s for s in result.symbols if s.kind == "global"}
  # Single-target module-scope assignments become global symbols,
  # including annotated assignments (tree-sitter unifies the node) and
  # plain writeable globals -- the kind encodes scope, not constness.
  assert "pkg.mod.__version__" in globals
  assert "pkg.mod.logger" in globals
  assert "pkg.mod.MAX_RETRIES" in globals
  assert "pkg.mod.SPEED" in globals
  assert "pkg.mod.LIMIT" in globals
  # A bare annotation (`X: T`, no value) also declares a global.
  assert "pkg.mod.DECLARED_ONLY" in globals
  assert globals["pkg.mod.DECLARED_ONLY"].signature == "DECLARED_ONLY: int"
  # Tuple targets and `__all__` are not globals.
  assert not any(name.endswith(".A") or name.endswith(".B") for name in globals)
  assert "pkg.mod.__all__" not in globals
  # Signature carries the full assignment statement.
  assert globals["pkg.mod.MAX_RETRIES"].signature == "MAX_RETRIES = 1024"
  # A plain writeable global keeps kind "global" -- scope, not constness.
  assert globals["pkg.mod.logger"].kind == "global"
  assert globals["pkg.mod.logger"].signature == 'logger = logging.getLogger("pkg.mod")'
  # Module header pairs mirror the promoted constants.
  pairs = dict(result.module_header.constants)
  assert pairs["MAX_RETRIES"] == "1024"
  assert pairs["LIMIT"] == "4"


def test_module_header_collects_import_lines_and_bindings():
  source = '''import pandas as pd
import numpy.linalg
from numpy import linalg
'''
  header = _extract(source).module_header
  assert header.import_lines == [
      "import pandas as pd", "import numpy.linalg", "from numpy import linalg"
  ]
  assert header.bindings == ["pd=pandas", "numpy=numpy", "linalg=numpy.linalg"]
  assert header.using_directives == []


def test_module_header_omitted_when_no_header_content():
  result = _extract("def f(): pass\n")
  assert result.module_header.import_lines == []
  assert result.module_header.constants == []
  assert not any(s.kind == "global" for s in result.symbols)


def test_extract_module_function_and_class_with_methods():
  result = _extract("""
def helper(x):
    return x + 1

class Greeter:
    \"\"\"Greets people.\"\"\"

    @staticmethod
    def norm(v):
        return abs(v)

    @property
    def label(self):
        return "hi"

    def greet(self, name):
        return self.norm(len(name)) + helper(name)
""")
  # Module prefix: Python symbols are named ``mod.fn`` (the path here
  # is pkg/mod.py), keeping ids unique across modules.
  by_name = {s.qualified_name: s for s in result.symbols}
  assert set(by_name) == {
      "pkg.mod.helper",
      "pkg.mod.Greeter",
      "pkg.mod.Greeter.norm",
      "pkg.mod.Greeter.label",
      "pkg.mod.Greeter.greet",
  }
  helper = by_name["pkg.mod.helper"]
  assert helper.kind == "function"
  assert helper.signature == "helper(x)"
  assert helper.relative_path == "pkg/mod.py"
  greet = by_name["pkg.mod.Greeter.greet"]
  assert greet.kind == "method"
  assert greet.parent_symbol_id == "|pkg.mod.Greeter"
  # Decorators surface as keywords without changing `kind` — Phase 3
  # needs kind == method to build containment edges.
  assert by_name["pkg.mod.Greeter.norm"].keywords == ("staticmethod",)
  assert by_name["pkg.mod.Greeter.label"].keywords == ("property",)
  assert by_name["pkg.mod.Greeter"].docstring == "Greets people."
  # Span starts at the decorator line, not the `def` line.
  assert (by_name["pkg.mod.Greeter.norm"].start_line
          < by_name["pkg.mod.Greeter.norm"].end_line)


def test_import_normalization_drops_aliases_keeps_dotted_roots():
  result = _extract("""
import os
import numpy.linalg as la
from pandas import DataFrame as DF
from . import sibling
from .relative import thing
""")
  assert result.module_imports.to_dict()["imports"]["python"] == [
      "numpy.linalg",
      "os",
      "pandas",
  ]


def test_import_bindings_cover_alias_dotted_and_from_forms():
  """Binding map: the in-file name -> the path it denotes.

  Plain dotted imports bind their first component (Python semantics:
  ``import numpy.linalg`` binds ``numpy``); aliased imports bind the
  alias; from-imports bind each imported name (``as`` renames
  included). Relative imports are intra-package wiring and bind
  nothing.
  """
  result = _extract("""
import os
import numpy.linalg
import numpy.linalg as la
import pandas as pd
from pandas import DataFrame as DF
from numpy import linalg
from . import sibling
from .relative import thing
""")
  assert result.module_imports.to_dict()["imports"]["python"] == [
      "numpy",
      "numpy.linalg",
      "os",
      "pandas",
  ]
  assert result.module_imports.to_dict()["bindings"] == [
      "DF=pandas.DataFrame",
      "la=numpy.linalg",
      "linalg=numpy.linalg",
      "numpy=numpy",
      "os=os",
      "pd=pandas",
  ]


def test_call_classification_self_vs_plain_vs_attribute():
  result = _extract("""
class Widget:
    def render(self):
        return self.paint() + factory() + self.palette.stroke()
""")
  render = next(
      s for s in result.symbols if s.qualified_name == "pkg.mod.Widget.render")
  kinds = {(c.call_kind, c.callee_name, c.receiver) for c in render.calls}
  assert ("self", "paint", "self") in kinds
  assert ("plain", "factory", "") in kinds
  assert ("attribute", "stroke", "self.palette") in kinds
  # Dynamic evidence recorded, never resolved to an edge here.
  assert [(d.receiver_expr, d.method_name) for d in render.dynamic_calls
         ] == [("self.palette", "stroke")]


def test_dynamic_self_calls_captured():
  result = _extract("""
class Runner:
    def go(self):
        return self.strategy.execute()
""")
  run = next(s for s in result.symbols if s.qualified_name == "pkg.mod.Runner.go")
  assert [(d.receiver_expr, d.method_name) for d in run.dynamic_calls
         ] == [("self.strategy", "execute")]


def test_ast_hash_invariant_under_formatting_and_comments():
  """Formatting-only edits must not change the hash."""
  original = "def f(x):\n    return x + 1\n"
  reformatted = ("# a leading comment\n"
                 "def f( x ):\n"
                 "    # inner comment\n"
                 "    return   x+1\n"
                 "# trailing comment\n")
  original_hash = _extract(original).symbols[0].ast_hash
  reformatted_hash = _extract(reformatted).symbols[0].ast_hash
  assert original_hash == reformatted_hash


def test_ast_hash_changes_on_token_level_edit():
  original = "def f(x):\n    return x + 1\n"
  edited = "def f(x):\n    return x + 2\n"
  assert _extract(original).symbols[0].ast_hash != _extract(edited).symbols[0].ast_hash


def test_extracted_symbol_round_trip():
  result = _extract(
      "def f(x):\n    return self\n" if False else "def f(x):\n    return x\n")
  symbol = result.symbols[0]
  clone = ExtractedSymbol.from_dict(symbol.to_dict())
  assert clone == symbol


def test_invalid_symbol_kinds_rejected():
  with pytest.raises(ValueError):
    ExtractedSymbol(
        symbol_id="|f",
        kind="banana",
        qualified_name="f",
        signature="f()",
        relative_path="m.py",
        start_line=1,
        end_line=1,
        ast_hash="abc",
    )
  with pytest.raises(ValueError):
    # method without parent_symbol_id is invalid.
    ExtractedSymbol(
        symbol_id="|C.f",
        kind="method",
        qualified_name="C.f",
        signature="f()",
        relative_path="m.py",
        start_line=1,
        end_line=1,
        ast_hash="abc",
    )


def test_parse_error_on_grammar_failure():
  """tree-sitter is error-tolerant: a malformed function still yields a
  (partial) function_definition. The adapter must not crash, and must
  still extract the *rest* of the file."""
  # Malformed input does not throw: ERROR-tolerant parsing yields a
  # degraded symbol record (graceful degradation).
  broken = _extract("def f(:\n")
  assert [s.qualified_name for s in broken.symbols] == ["pkg.mod.f"]
  # The rest of the file still parses normally.
  mixed = _extract("def good():\n    return 1\n\ndef f(:\n")
  assert [s.qualified_name for s in mixed.symbols] == ["pkg.mod.good", "pkg.mod.f"]


def test_leading_comments_attach_only_when_adjacent():
  """The comment block directly above a definition becomes its
  `leading_comments`; a blank-line gap breaks attachment, and the
  in-body docstring is unaffected (it already reaches the summarizer
  via the raw source slice)."""
  result = _extract("""
# File banner.


# Detached docs (blank line below).


# Adjacent docs for add.
# Second line.
def add(a, b):
    \"\"\"Add numbers.\"\"\"
    return a + b


def plain():
    return 1


@deco
def decorated():
    return 2


# Class docs.
class Greeter:
    \"\"\"Greets people.\"\"\"

    # Method lead.
    def greet(self):
        return "hi"


# Global docs.
VERSION = "1.0"

# Trailing comment attaches to nothing.
""")
  by_name = {s.qualified_name: s for s in result.symbols}
  assert by_name["pkg.mod.add"].leading_comments == (
      "Adjacent docs for add.\nSecond line.")
  assert by_name["pkg.mod.add"].docstring == "Add numbers."
  assert by_name["pkg.mod.plain"].leading_comments == ""
  assert by_name["pkg.mod.decorated"].leading_comments == ""
  assert by_name["pkg.mod.Greeter"].leading_comments == "Class docs."
  assert by_name["pkg.mod.Greeter"].docstring == "Greets people."
  assert by_name["pkg.mod.Greeter.greet"].leading_comments == "Method lead."
  assert by_name["pkg.mod.VERSION"].leading_comments == "Global docs."


def test_leading_comments_above_decorator_attach():
  """A comment directly above a decorator line documents the decorated
  definition (the anchor is the decorated_definition wrapper)."""
  result = _extract("""
# Cached computation.
@functools.lru_cache
def expensive(x):
    return x
""")
  by_name = {s.qualified_name: s for s in result.symbols}
  assert by_name["pkg.mod.expensive"].leading_comments == "Cached computation."


def test_src_layout_names_drop_the_container_directory(tmp_path):
  adapter = _src_adapter(tmp_path)
  result = parse_one(PythonAdapter,
                     "src/pkg/mod.py",
                     "def f():\n  return 1\n",
                     adapter=adapter)
  names = {s.qualified_name for s in result.symbols}
  assert names == {"pkg.mod.f"}


def test_src_layout_package_init_names_the_root_itself(tmp_path):
  adapter = _src_adapter(tmp_path)
  result = parse_one(PythonAdapter,
                     "src/pkg/__init__.py",
                     "def f():\n  return 1\n",
                     adapter=adapter)
  names = {s.qualified_name for s in result.symbols}
  assert names == {"pkg.f"}


def test_no_roots_keeps_verbatim_path_naming(tmp_path):
  result = parse_one(PythonAdapter,
                     "src/pkg/mod.py",
                     "def f():\n  return 1\n",
                     adapter=PythonAdapter(str(tmp_path)))
  names = {s.qualified_name for s in result.symbols}
  assert names == {"src.pkg.mod.f"}


def test_flat_layout_names_unchanged_by_roots(tmp_path):
  (tmp_path / "pkg").mkdir()
  (tmp_path / "pkg" / "mod.py").write_text("def f():\n  return 1\n")
  adapter = PythonAdapter(str(tmp_path))
  result = parse_one(PythonAdapter,
                     "pkg/mod.py",
                     "def f():\n  return 1\n",
                     adapter=adapter)
  names = {s.qualified_name for s in result.symbols}
  assert names == {"pkg.mod.f"}


def test_segment_prefix_is_not_a_root_match(tmp_path):
  adapter = _src_adapter(tmp_path)
  result = parse_one(PythonAdapter,
                     "src/pkgx/mod.py",
                     "def f():\n  return 1\n",
                     adapter=adapter)
  names = {s.qualified_name for s in result.symbols}
  assert names == {"src.pkgx.mod.f"}


def test_local_module_names_are_phrased_against_roots(tmp_path):
  adapter = _src_adapter(tmp_path)
  names = adapter.local_module_names("src/pkg/sub/mod.py", "pkg")
  assert names == {"pkg", "pkg.sub", "pkg.sub.mod"}
  assert "src" not in names
  assert "src.pkg" not in names
