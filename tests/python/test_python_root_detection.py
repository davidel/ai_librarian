"""Acceptance tests for adapter-owned Python root detection (A1-A7).

The contract under test: ``PythonAdapter(package_root)`` detects the
package's import roots from the on-disk tree itself (declared ->
observed -> layout), hard-fails on a missing/invalid root, and names
symbols against the detected roots — never rootless, never against a
loader-supplied guess. All trees are synthetic tmpdirs; the real-repo
fixtures (httpx/attrs) informed the shapes but are not read here.
"""

import pytest

from ai_librarian.parsing.python.python_adapter import PythonAdapter


def _write(root, rel, text):
  path = root / rel
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(text)
  return path


def _names(adapter, rel):
  result = adapter.extract_file(rel, "def f():\n  return 1\n")
  return {s.qualified_name for s in result.symbols}


def test_a1_httpx_at_root_observed(tmp_path):
  # Flat layout, package imports itself: observed evidence wins.
  _write(tmp_path, "httpx/__init__.py", "from httpx import _client\n")
  _write(tmp_path, "httpx/_client.py", "import httpx\n\n\ndef f():\n  return 1\n")
  adapter = PythonAdapter(str(tmp_path))
  assert adapter.detected_roots == (("httpx",), "observed")
  assert _names(adapter, "httpx/_client.py") == {"httpx._client.f"}


def test_a2_attrs_hatch_manifest(tmp_path):
  # hatchling declares both packages under src/: manifest wins.
  _write(
      tmp_path, "pyproject.toml", "[build-system]\n"
      'requires = ["hatchling"]\n'
      'build-backend = "hatchling.build"\n\n'
      "[tool.hatch.build.targets.wheel]\n"
      'packages = ["src/attr", "src/attrs"]\n')
  _write(tmp_path, "src/attr/__init__.py", "")
  _write(tmp_path, "src/attr/_make.py", "def f():\n  return 1\n")
  _write(tmp_path, "src/attrs/__init__.py", "from attr import _make\n")
  adapter = PythonAdapter(str(tmp_path))
  assert adapter.detected_roots == (("attr", "attrs"), "manifest")
  assert _names(adapter, "src/attr/_make.py") == {"attr._make.f"}


def test_a3_attrs_without_manifest_observed(tmp_path):
  # Same tree, no manifest: self-import evidence alone suffices.
  _write(tmp_path, "src/attr/__init__.py", "")
  _write(tmp_path, "src/attr/_make.py", "def f():\n  return 1\n")
  _write(tmp_path, "src/attrs/__init__.py",
         "from attr import _make\nfrom attrs import _make as m\n")
  adapter = PythonAdapter(str(tmp_path))
  assert adapter.detected_roots == (("attr", "attrs"), "observed")
  assert _names(adapter, "src/attr/_make.py") == {"attr._make.f"}


def test_a4_duplicated_container_collapses(tmp_path):
  # httpx/httpx/...: the outer same-named directory is a container.
  _write(tmp_path, "httpx/httpx/__init__.py", "from httpx import _client\n")
  _write(tmp_path, "httpx/httpx/_client.py", "import httpx\n\n\ndef f():\n  return 1\n")
  adapter = PythonAdapter(str(tmp_path))
  assert adapter.detected_roots == (("httpx",), "observed")
  assert _names(adapter, "httpx/httpx/_client.py") == {"httpx._client.f"}


def test_a5_foreign_tree_finds_no_roots(tmp_path):
  # A non-Python tree (C++ repo shape): no roots, no crash.
  _write(tmp_path, "include/foo.h", "#pragma once\n")
  _write(tmp_path, "src/main.cpp", "int main() { return 0; }\n")
  adapter = PythonAdapter(str(tmp_path))
  assert adapter.detected_roots == ((), "unknown")
  assert adapter.package_roots == ()


@pytest.mark.parametrize("bad", [None, "", "   ", 123])
def test_a6_invalid_package_root_hard_fails(tmp_path, bad):
  with pytest.raises((ValueError, TypeError)):
    PythonAdapter(bad)


def test_a6_missing_and_file_roots_hard_fail(tmp_path):
  with pytest.raises(ValueError):
    PythonAdapter(str(tmp_path / "does-not-exist"))
  file_path = _write(tmp_path, "mod.py", "")
  with pytest.raises(ValueError):
    PythonAdapter(str(file_path))


def test_setuptools_package_dir_prefix_combines_with_packages(tmp_path):
  # `package-dir = {"" = "src"}` is a *prefix* for listed packages,
  # not a root of its own: the declaration names `src/pkg`.
  _write(tmp_path, "src/pkg/mod.py", "def f():\n    return 1\n")
  _write(
      tmp_path, "pyproject.toml", '[project]\nname = "x"\n\n'
      '[tool.setuptools]\npackages = ["pkg"]\npackage-dir = {"" = "src"}\n')
  adapter = PythonAdapter(str(tmp_path))
  assert adapter.detected_roots == (("pkg",), "manifest")
  assert _names(adapter, "src/pkg/mod.py") == {"pkg.mod.f"}


def test_stale_declaration_dropped_falls_back_to_layout(tmp_path):
  _write(tmp_path, "real/mod.py", "def f():\n    return 1\n")
  _write(tmp_path, "pyproject.toml", '[project]\nname = "stalepkg"\n\n'
         '[tool.setuptools]\npackages = ["ghost"]\n')
  adapter = PythonAdapter(str(tmp_path))
  assert adapter.detected_roots == (("real",), "derived")


def test_non_import_dirs_and_invalid_identifiers_yield_no_roots(tmp_path):
  _write(tmp_path, "tests/test_x.py", "def test_x():\n    pass\n")
  _write(tmp_path, "scripts/tool.py", "print('hi')\n")
  adapter = PythonAdapter(str(tmp_path))
  assert adapter.detected_roots == ((), "unknown")
  other = tmp_path / "other"
  other.mkdir()
  _write(other, "my-lib/mod.py", "def f():\n    return 1\n")
  assert PythonAdapter(str(other)).detected_roots == ((), "unknown")


def test_a7_src_layout_interpretation_agrees_with_naming(tmp_path):
  _write(tmp_path, "src/pkg/__init__.py", "")
  _write(tmp_path, "src/pkg/mod.py", "def f():\n  return 1\n")
  adapter = PythonAdapter(str(tmp_path))
  assert _names(adapter, "src/pkg/mod.py") == {"pkg.mod.f"}
  record = {
      "coordinates": {
          "relative_path": "src/pkg/mod.py"
      },
      "qualified_name": "pkg.mod.f",
  }
  package = {
      "import_roots": list(adapter.detected_roots[0]),
      "import_origin": adapter.detected_roots[1],
  }
  view = PythonAdapter.interpretation(record, package)
  assert view is not None
  assert view["symbol_ref"] == "pkg.mod.f"
  assert view["snippet"] == "from pkg.mod import f"
