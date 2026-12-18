"""Acceptance tests for adapter-owned Python root detection (A1-A8).

The contract under test: ``PythonAdapter(package_root)`` detects the
package's import roots from the on-disk tree itself — a backed
manifest declaration rules exclusively; otherwise every guess is
gathered and the strongest evidence wins (observed ∪ layout) — and
names symbols against the detected roots, never rootless and never
against a loader-supplied guess. Hard-fails on a missing/invalid
root. All trees are synthetic tmpdirs; the real-repo fixtures
(httpx/attrs/pydantic/sqlalchemy) informed the shapes but are not
read here.
"""

import pytest

from ai_librarian.parsing.python.python_adapter import PythonAdapter

from .conftest import parse_one


def _write(root, rel, text):
  path = root / rel
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(text)
  return path


def _names(adapter, rel):
  result = parse_one(PythonAdapter, rel, "def f():\n  return 1\n", adapter=adapter)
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


def test_a8_thin_observed_guess_never_suppresses_layout(tmp_path):
  # A package-root workspace whose only self-import evidence is one
  # coincidental name (a plugin file importing its own tool) must
  # not blind detection to the rest of the tree: every guess is
  # gathered, and the observed clue joins the layout anchors instead
  # of replacing them. `json` here is a sibling module, so it stays
  # a local root and imports of it verdict INTERNAL, not KNOWN.
  _write(tmp_path, "mypy.py", "import mypy\n\n\ndef plugin():\n  return 1\n")
  _write(tmp_path, "json.py", "def dumps(obj):\n  return str(obj)\n")
  _write(tmp_path, "main.py",
         "from json import dumps\n\n\ndef run():\n  return dumps({})\n")
  adapter = PythonAdapter(str(tmp_path))
  roots, origin = adapter.detected_roots
  assert origin == "observed"
  assert {"mypy", "json", "main"} <= set(roots)
  assert _names(adapter, "json.py") == {"json.f"}
  assert "json" in adapter.local_module_names("json.py", str(tmp_path))


def test_a8_manifest_rules_over_guesses_exclusively(tmp_path):
  # A backed manifest declaration is authoritative: guesses that
  # would add roots beyond it are not consulted at all.
  _write(tmp_path, "pyproject.toml", '[project]\nname = "x"\n\n'
         '[tool.setuptools]\npackages = ["pkg"]\n')
  _write(tmp_path, "pkg/mod.py", "import stray\n\n\ndef f():\n  return 1\n")
  _write(tmp_path, "stray.py", "def g():\n  return 2\n")
  adapter = PythonAdapter(str(tmp_path))
  assert adapter.detected_roots == (("pkg",), "manifest")
  assert "stray" not in adapter.local_module_names("stray.py", str(tmp_path))


def test_a8_equal_length_roots_resolve_shallowest_first(tmp_path):
  # `sql/schema.py` under roots {schema, sql}: both single-segment
  # roots match (`sql` at index 0, `schema` at index 1); the
  # shallowest position wins, so the module is `sql.schema` — never
  # `schema` — regardless of root ordering, while the top-level
  # `schema.py` shim keeps its own bare name.
  _write(tmp_path, "schema.py", "def top():\n  return 0\n")
  _write(tmp_path, "sql/__init__.py", "")
  _write(tmp_path, "sql/schema.py", "def f():\n  return 1\n")
  adapter = PythonAdapter(str(tmp_path))
  assert "sql" in adapter.package_roots
  assert "schema" in adapter.package_roots
  names = _names(adapter, "sql/schema.py")
  assert names == {"sql.schema.f"}
  assert _names(adapter, "schema.py") == {"schema.f"}
