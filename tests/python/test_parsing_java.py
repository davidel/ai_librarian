"""Java adapter tests, JDK-gated.

Exercises the public batch ``parse`` surface via the shared
``parse_one`` harness (worker-backed dispatch through
``worker.serve`` in-process — hermetic, no spawned pool), plus the
adapter's naming/scope hooks. Skipped entirely when no JDK is
present: the whole backend is the javac Compiler Tree API, and
nothing honest can be asserted without it.
"""

import shutil

import pytest

from ai_librarian.parsing.java.java_adapter import JavaAdapter
from ai_librarian.parsing.language_registry import (
    adapter_for_language,
    canonical_languages,
    get_adapter,
)

pytestmark = pytest.mark.skipif(shutil.which("javac") is None,
                                reason="JDK (javac) not available")


@pytest.fixture(scope="module")
def package_root(tmp_path_factory):
  """Copy the golden Java fixtures into a package-shaped temp root."""
  import os
  root = tmp_path_factory.mktemp("java_pkg")
  src = os.path.join(os.path.dirname(__file__), "fixtures", "java")
  for name in os.listdir(src):
    shutil.copy(os.path.join(src, name), root / name)
  return str(root)


@pytest.fixture(scope="module")
def parsed(package_root):
  """One batch parse of the whole fixture set (worker-backed path)."""
  from ai_librarian.parsing.base import ParseContext
  from ai_librarian.parsing.worker import serve

  def run_parse(request):
    return serve(request)

  files = [
      "Payment.java", "OrderService.java", "Broken.java", "Shape.java", "Circle.java",
      "Color.java"
  ]
  adapter = JavaAdapter(package_root, parse_ctx=ParseContext(run_parse=run_parse))
  return adapter.parse(files)


def _result(parsed, rel):
  return parsed[rel]


def test_all_files_covered(parsed):
  for rel in ("Payment.java", "OrderService.java", "Shape.java", "Circle.java",
              "Color.java"):
    assert _result(parsed, rel) is not None, rel


def test_broken_file_soft_failure(parsed):
  # javac's error recovery recovers the class + method, so the file
  # is covered; the point is that the parse never raises.
  result = _result(parsed, "Broken.java")
  assert result is not None
  names = {s.qualified_name for s in result.symbols}
  assert "Broken" in names
  assert "Broken.half" in names


def test_kinds(package_root):
  from ai_librarian.parsing.base import ParseContext
  from ai_librarian.parsing.worker import serve

  def run_parse(request):
    return serve(request)

  adapter = JavaAdapter(package_root, parse_ctx=ParseContext(run_parse=run_parse))
  results = adapter.parse(
      ["Payment.java", "OrderService.java", "Shape.java", "Color.java"])
  kinds = {}
  for result in results.values():
    for symbol in result.symbols:
      kinds[symbol.qualified_name] = symbol.kind
  assert kinds["Payment"] == "struct"  # record
  assert kinds["OrderService"] == "class"
  assert kinds["Shape"] == "interface"
  assert kinds["Color"] == "class"  # enum maps to class
  assert kinds["OrderService.register"] == "method"
  assert kinds["Shape.area"] == "method"
  assert kinds["Color.isWarm"] == "method"


def test_method_parent_symbol_id(package_root):
  from ai_librarian.parsing.base import ParseContext
  from ai_librarian.parsing.worker import serve

  def run_parse(request):
    return serve(request)

  adapter = JavaAdapter(package_root, parse_ctx=ParseContext(run_parse=run_parse))
  result = adapter.parse(["OrderService.java"])["OrderService.java"]
  by_name = {s.qualified_name: s for s in result.symbols}
  parent = by_name["OrderService.register"].parent_symbol_id
  assert parent is not None
  assert parent.endswith("|OrderService")


def test_record_components_skipped(package_root):
  from ai_librarian.parsing.base import ParseContext
  from ai_librarian.parsing.worker import serve

  def run_parse(request):
    return serve(request)

  adapter = JavaAdapter(package_root, parse_ctx=ParseContext(run_parse=run_parse))
  result = adapter.parse(["Payment.java"])["Payment.java"]
  names = {s.qualified_name for s in result.symbols}
  assert "Payment.id" not in names
  assert "Payment.cents" not in names
  assert "Payment.tags" not in names


def test_class_field_is_global(package_root):
  from ai_librarian.parsing.base import ParseContext
  from ai_librarian.parsing.worker import serve

  def run_parse(request):
    return serve(request)

  adapter = JavaAdapter(package_root, parse_ctx=ParseContext(run_parse=run_parse))
  result = adapter.parse(["OrderService.java"])["OrderService.java"]
  names = {s.qualified_name for s in result.symbols}
  assert "OrderService.byId" in names


def test_docstring(package_root):
  from ai_librarian.parsing.base import ParseContext
  from ai_librarian.parsing.worker import serve

  def run_parse(request):
    return serve(request)

  adapter = JavaAdapter(package_root, parse_ctx=ParseContext(run_parse=run_parse))
  result = adapter.parse(["Payment.java"])["Payment.java"]
  by_name = {s.qualified_name: s for s in result.symbols}
  assert "first tag" in by_name["Payment.firstTag"].docstring


def test_imports(package_root):
  from ai_librarian.parsing.base import ParseContext
  from ai_librarian.parsing.worker import serve

  def run_parse(request):
    return serve(request)

  adapter = JavaAdapter(package_root, parse_ctx=ParseContext(run_parse=run_parse))
  result = adapter.parse(["Payment.java"])["Payment.java"]
  imports = result.module_imports.imports
  assert set(imports) == {"java"}
  assert "java.util.ArrayList" in imports["java"]
  assert "java.util.List" in imports["java"]


def test_module_header(package_root):
  from ai_librarian.parsing.base import ParseContext
  from ai_librarian.parsing.worker import serve

  def run_parse(request):
    return serve(request)

  adapter = JavaAdapter(package_root, parse_ctx=ParseContext(run_parse=run_parse))
  result = adapter.parse(["Payment.java"])["Payment.java"]
  header = result.module_header
  assert "java.util.ArrayList" in header.import_lines


def test_detect_import_roots(package_root):
  adapter = JavaAdapter(package_root)
  roots, origin = adapter.detected_roots
  assert origin == "observed"
  assert "com" in roots


def test_local_module_names(package_root):
  adapter = JavaAdapter(package_root)
  names = adapter.local_module_names("Payment.java", package_root)
  assert "com.acme.demo" in names
  assert "com.acme" in names
  assert "com" in names


def test_import_roots_ladder():
  assert JavaAdapter.import_roots("java.util.List") == ("java.util.List", "java.util",
                                                        "java")
  assert JavaAdapter.import_roots("com.acme.demo.Payment") == ("com.acme.demo.Payment",
                                                               "com.acme.demo",
                                                               "com.acme", "com")


def test_is_builtin_import():
  assert JavaAdapter.is_builtin_import("java.util.List", ())
  assert JavaAdapter.is_builtin_import("javax.swing.JFrame", ())
  assert not JavaAdapter.is_builtin_import("com.acme.demo.Payment", ())
  assert not JavaAdapter.is_builtin_import("org.apache.commons.Foo", ())


def test_registry_wiring():
  from ai_librarian.parsing.language_registry import ensure_registered
  ensure_registered()
  assert adapter_for_language("java") is JavaAdapter
  assert get_adapter("src/Payment.java") is JavaAdapter
  assert canonical_languages()[-1] == "java"
