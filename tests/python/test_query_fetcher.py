"""Tests for `fetch_symbol_source` (query/fetcher.py).

Source text comes only from files stored in the index; a miss
reports `unavailable` honestly. All seeding goes through public
store upserts; no `_`-prefixed internals.
"""

import json

import pytest

from ai_librarian.models import (
    InstallSpec,
    PackageRecord,
    SourceCoordinate,
    SymbolMetadata,
)
from ai_librarian.query.fetcher import SourceFetcher
from ai_librarian.storage.sqlite_store import SQLiteIndexStore


def _package(package_id,
             name,
             origin_type="local",
             repo_url=None,
             repo_subpath="",
             version="v1",
             install_spec=None,
             language="python",
             import_roots=(),
             import_origin="unknown",
             cmake_targets=(),
             cmake_origin="unknown",
             script_names=None):
  return PackageRecord(package_id=package_id,
                       name=name,
                       version=version,
                       language=language,
                       origin_type=origin_type,
                       repo_url=repo_url,
                       root_folder_name=name,
                       repo_subpath=repo_subpath,
                       install_spec=install_spec,
                       import_roots=import_roots,
                       import_origin=import_origin,
                       cmake_targets=cmake_targets,
                       cmake_origin=cmake_origin,
                       script_names=script_names)


def _symbol(symbol_id,
            package_id,
            relative_path,
            start_line,
            end_line,
            name=None,
            summary="does the thing",
            language="python"):
  return SymbolMetadata(
      symbol_id=symbol_id,
      package_id=package_id,
      language=language,
      kind="function",
      qualified_name=name or symbol_id.rsplit("|", 1)[-1],
      signature=f"def {name or symbol_id}(): ...",
      summary=summary,
      parameters_desc={},
      coordinates=SourceCoordinate(package_id=package_id,
                                   version="v1",
                                   relative_path=relative_path,
                                   start_line=start_line,
                                   end_line=end_line,
                                   ast_hash=f"h-{symbol_id}"),
  )


@pytest.fixture
def store(tmp_path):
  s = SQLiteIndexStore(uri=str(tmp_path / "index.db"), embedding_dimension=8)
  yield s
  s.close()


def test_fetch_source_from_index(store):
  store.upsert_package(_package("local:mylib", "mylib"))
  store.upsert_symbol(
      _symbol("local:mylib|compute", "local:mylib", "mod.py", 2, 3, name="compute"))
  store.put_file("local:mylib", "mod.py", "line1\nline2\nline3\nline4\n")
  result = SourceFetcher(store).fetch("local:mylib|compute")
  assert result["source_location"] == "index"
  assert result["source_text"] == "line2\nline3\n"
  assert result["package_name"] == "mylib"
  assert result["qualified_name"] == "compute"
  assert result["coordinates"] == {
      "relative_path": "mod.py",
      "start_line": 2,
      "end_line": 3,
  }


def test_fetch_remote_package_reads_stored_text(store):
  store.upsert_package(
      _package("github:org/repo",
               "repo",
               origin_type="github",
               repo_url="https://github.com/org/repo",
               version="abc123"))
  store.upsert_symbol(
      _symbol("github:org/repo|engine",
              "github:org/repo",
              "core/engine.py",
              5,
              8,
              name="engine"))
  store.put_file("github:org/repo", "core/engine.py",
                 "1\n2\n3\n4\nfive\nsix\nseven\neight\n")
  result = SourceFetcher(store).fetch("github:org/repo|engine")
  assert result["source_location"] == "index"
  assert result["source_text"] == "five\nsix\nseven\neight\n"


def test_fetch_reports_unavailable_without_stored_text(store):
  store.upsert_package(_package("local:mylib", "mylib"))
  store.upsert_symbol(
      _symbol("local:mylib|compute", "local:mylib", "mod.py", 1, 2, name="compute"))
  result = SourceFetcher(store).fetch("local:mylib|compute")
  assert result["source_text"] is None
  assert result["source_location"] == "unavailable"


def test_fetch_reports_unavailable_when_span_outside_stored_text(store):
  store.upsert_package(_package("local:mylib", "mylib"))
  store.upsert_symbol(
      _symbol("local:mylib|compute", "local:mylib", "mod.py", 9, 10, name="compute"))
  store.put_file("local:mylib", "mod.py", "only\ntwo\nlines\n")
  result = SourceFetcher(store).fetch("local:mylib|compute")
  assert result["source_text"] is None
  assert result["source_location"] == "unavailable"


def test_internal_deps_source_from_index(store):
  store.upsert_package(_package("local:owner", "owner"))
  store.upsert_package(_package("local:dep", "dep"))
  store.upsert_symbol(_symbol("local:owner|run",
                              "local:owner",
                              "run.py",
                              1,
                              1,
                              name="run"),
                      dependencies=["local:dep|help"])
  store.upsert_symbol(
      _symbol("local:dep|help", "local:dep", "help.py", 2, 2, name="help"))
  store.put_file("local:dep", "help.py", "h1\ndef help():\n")
  result = SourceFetcher(store).fetch("local:owner|run", include_internal_deps=True)
  dep = result["internal_deps"][0]
  assert dep["source_location"] == "index"
  assert dep["source_text"] == "def help():\n"


def test_fetch_unknown_symbol_id_is_a_clean_error(store):
  fetcher = SourceFetcher(store)
  with pytest.raises(LookupError, match="Unknown symbol_id"):
    fetcher.fetch("local:mylib|nope")
  # Bookkeeping records (no coordinates) are equally unresolvable.
  store.set("symbol", "pkg:local:mylib:imports", {"raw": ["import x"]})
  with pytest.raises(LookupError, match="Unknown symbol_id"):
    fetcher.fetch("pkg:local:mylib:imports")


def test_fetch_include_internal_deps_attaches_cross_package_callees(store):
  store.upsert_package(_package("local:pkg_a", "pkg_a"))
  store.upsert_package(_package("local:pkg_b", "pkg_b"))
  store.put_file("local:pkg_b", "callee.py", "l1\nl2\nl3\n")
  # Caller depends on an intra-package sibling (must be excluded) and
  # a cross-package callee (must be attached with resolved source).
  store.upsert_symbol(_symbol("local:pkg_a|caller",
                              "local:pkg_a",
                              "main.py",
                              1,
                              2,
                              name="caller"),
                      dependencies=["local:pkg_a|sibling", "local:pkg_b|callee"])
  store.upsert_symbol(
      _symbol("local:pkg_a|sibling", "local:pkg_a", "main.py", 4, 5, name="sibling"))
  store.upsert_symbol(
      _symbol("local:pkg_b|callee", "local:pkg_b", "callee.py", 2, 3, name="callee"))
  result = SourceFetcher(store).fetch("local:pkg_a|caller", include_internal_deps=True)
  assert len(result["internal_deps"]) == 1
  dep = result["internal_deps"][0]
  assert dep["symbol_id"] == "local:pkg_b|callee"
  assert dep["package_name"] == "pkg_b"
  assert dep["source_text"] == "l2\nl3\n"
  assert dep["source_location"] == "index"


def test_fetch_internal_deps_survive_missing_and_remote_dep(store):
  store.upsert_package(_package("local:pkg_a", "pkg_a"))
  store.upsert_package(
      _package("github:org/repo",
               "repo",
               origin_type="github",
               repo_url="https://github.com/org/repo",
               version="abc123"))
  store.upsert_symbol(_symbol("local:pkg_a|caller",
                              "local:pkg_a",
                              "main.py",
                              1,
                              2,
                              name="caller"),
                      dependencies=["local:pkg_a|ghost", "github:org/repo|remote_fn"])
  store.upsert_symbol(
      _symbol("github:org/repo|remote_fn",
              "github:org/repo",
              "mod.py",
              1,
              4,
              name="remote_fn"))
  result = SourceFetcher(store).fetch("local:pkg_a|caller", include_internal_deps=True)
  assert len(result["internal_deps"]) == 1
  dep = result["internal_deps"][0]
  assert dep["symbol_id"] == "github:org/repo|remote_fn"
  assert dep["source_text"] is None
  assert dep["source_location"] == "unavailable"


def _spec(**overrides):
  values = {
      "method": "pip",
      "commands": ["pip install retrykit==1.2.0"],
      "import_snippet": "from retrykit import retry",
      "prerequisites": ["Python 3.10+"],
      "verification": "manifest",
      "derived_from": "pyproject.toml",
  }
  values.update(overrides)
  return InstallSpec(**values)


def test_fetch_includes_package_block(store):
  store.upsert_package(
      _package("local:retrykit", "retrykit", version="1.2.0", install_spec=_spec()))
  store.upsert_symbol(
      _symbol("local:retrykit|retry", "local:retrykit", "retry.py", 1, 2, name="retry"))
  result = SourceFetcher(store).fetch("local:retrykit|retry")
  block = result["package"]
  assert block is not None
  assert set(block) == {
      "package_id",
      "name",
      "version",
      "language",
      "origin_type",
      "repo_url",
      "repo_subpath",
      "import_roots",
      "provisioning",
      "link",
      "invocation",
  }
  assert block["package_id"] == "local:retrykit"
  assert block["name"] == "retrykit"
  assert block["version"] == "1.2.0"
  assert block["language"] == "python"
  assert block["origin_type"] == "local"
  assert block["repo_url"] is None
  assert block["repo_subpath"] == ""
  assert block["import_roots"] == []
  assert block["link"] is None
  assert block["invocation"] is None
  provisioning = block["provisioning"]
  assert set(provisioning) == {
      "method", "verification", "derived_from", "prerequisites"
  }
  assert provisioning == {
      "method": "pip",
      "verification": "manifest",
      "derived_from": "pyproject.toml",
      "prerequisites": ["Python 3.10+"],
  }
  assert "commands" not in provisioning
  assert "import_snippet" not in provisioning
  # G5 regression guard: neither the command nor the snippet may
  # appear anywhere in the serialized payload.
  payload = json.dumps(result)
  assert "pip install retrykit" not in payload
  assert "from retrykit import retry" not in payload


def test_fetch_package_block_null_provisioning(store):
  store.upsert_package(_package("local:mylib", "mylib"))
  store.upsert_symbol(
      _symbol("local:mylib|compute", "local:mylib", "mod.py", 1, 2, name="compute"))
  result = SourceFetcher(store).fetch("local:mylib|compute")
  block = result["package"]
  assert block is not None
  assert block["package_id"] == "local:mylib"
  assert block["name"] == "mylib"
  assert block["provisioning"] is None


def test_fetch_stripped_provisioning(store):
  store.upsert_package(
      _package("local:mylib",
               "mylib",
               install_spec=_spec(method="custom",
                                  commands=[],
                                  import_snippet="import mylib",
                                  verification="stripped",
                                  derived_from="setup.py",
                                  prerequisites=["consult setup.py"])))
  store.upsert_symbol(
      _symbol("local:mylib|compute", "local:mylib", "mod.py", 1, 2, name="compute"))
  result = SourceFetcher(store).fetch("local:mylib|compute")
  provisioning = result["package"]["provisioning"]
  assert provisioning == {
      "method": "custom",
      "verification": "stripped",
      "derived_from": "setup.py",
      "prerequisites": ["consult setup.py"],
  }


def test_fetch_missing_package_record(store):
  store.upsert_symbol(
      _symbol("local:absent|orphan", "local:absent", "mod.py", 1, 2, name="orphan"))
  result = SourceFetcher(store).fetch("local:absent|orphan")
  assert result["package"] is None


def test_internal_deps_carry_package_block(store):
  store.upsert_package(_package("local:pkg_a", "pkg_a", install_spec=_spec()))
  store.upsert_package(
      _package("local:pkg_b",
               "pkg_b",
               install_spec=_spec(method="pip",
                                  commands=["pip install pkg-b"],
                                  import_snippet="import pkg_b",
                                  derived_from="setup.cfg")))
  store.upsert_symbol(_symbol("local:pkg_a|caller",
                              "local:pkg_a",
                              "caller.py",
                              1,
                              2,
                              name="caller"),
                      dependencies=["local:pkg_b|callee"])
  store.upsert_symbol(
      _symbol("local:pkg_b|callee", "local:pkg_b", "callee.py", 1, 2, name="callee"))
  result = SourceFetcher(store).fetch("local:pkg_a|caller", include_internal_deps=True)
  assert len(result["internal_deps"]) == 1
  dep = result["internal_deps"][0]
  block = dep["package"]
  assert block is not None
  assert block["package_id"] == "local:pkg_b"
  assert block["name"] == "pkg_b"
  provisioning = block["provisioning"]
  assert set(provisioning) == {
      "method", "verification", "derived_from", "prerequisites"
  }
  assert provisioning["derived_from"] == "setup.cfg"
  assert "pip install pkg-b" not in json.dumps(result)
  assert "import pkg_b" not in json.dumps(result)


def test_package_facts_round_trip_through_store(store):
  store.upsert_package(
      _package("local:pkg",
               "pkg",
               import_roots=("pkg",),
               import_origin="derived",
               cmake_targets=("mylib::foo",),
               cmake_origin="manifest",
               script_names={"tool": "pkg.cli:main"}))
  store.upsert_symbol(_symbol("local:pkg|f", "local:pkg", "pkg/mod.py", 1, 2, name="f"))
  result = SourceFetcher(store).fetch("local:pkg|f")
  block = result["package"]
  assert block["import_roots"] == ["pkg"]
  assert block["link"] == {
      "cmake": ["mylib::foo"],
      "origin": "manifest",
      "derived_from": "CMakeLists.txt",
  }
  assert block["invocation"]["scripts"] == {"tool": "pkg.cli:main"}
  assert block["invocation"]["origin"] == "manifest"


def test_fetched_package_facts_validate_origins(store):
  with pytest.raises(ValueError):
    _package("local:bad", "bad", import_origin="bogus")
  with pytest.raises(ValueError):
    _package("local:bad", "bad", cmake_origin="bogus")
  with pytest.raises(TypeError):
    _package("local:bad", "bad", import_roots=(1, 2))
  with pytest.raises(TypeError):
    _package("local:bad", "bad", script_names={"tool": 3})


def test_interpretation_python_derived_import(store):
  store.upsert_package(
      _package("local:retrykit",
               "retrykit",
               import_roots=("retry",),
               import_origin="derived"))
  store.upsert_symbol(
      _symbol("local:retrykit|retry", "local:retrykit", "retry.py", 1, 2, name="retry"))
  result = SourceFetcher(store).fetch("local:retrykit|retry")
  interp = result["interpretation"]
  assert interp["kind"] == "import"
  assert interp["snippet"] == "import retry"
  assert interp["symbol_ref"] == "retry.retry"
  assert interp["origin"] == "derived"


def test_interpretation_python_src_layout_symbol(store):
  store.upsert_package(
      _package("local:pkg", "pkg", import_roots=("pkg",), import_origin="derived"))
  store.upsert_symbol(
      _symbol("local:pkg|mod.f", "local:pkg", "pkg/mod.py", 1, 2, name="mod.f"))
  result = SourceFetcher(store).fetch("local:pkg|mod.f")
  interp = result["interpretation"]
  assert interp["kind"] == "import"
  assert interp["snippet"] == "from pkg.mod import f"
  assert interp["symbol_ref"] == "pkg.mod.f"


def test_interpretation_python_root_module(store):
  store.upsert_package(
      _package("local:pkg", "pkg", import_roots=("pkg",), import_origin="manifest"))
  store.upsert_symbol(
      _symbol("local:pkg|pkg", "local:pkg", "__init__.py", 1, 2, name="pkg"))
  result = SourceFetcher(store).fetch("local:pkg|pkg")
  interp = result["interpretation"]
  assert interp["kind"] == "import"
  assert interp["snippet"] == "import pkg"
  assert interp["origin"] == "manifest"


def test_interpretation_unknown_when_no_roots(store):
  store.upsert_package(_package("local:pkg", "pkg"))
  store.upsert_symbol(_symbol("local:pkg|f", "local:pkg", "pkg/mod.py", 1, 2, name="f"))
  result = SourceFetcher(store).fetch("local:pkg|f")
  assert result["interpretation"] == {
      "kind": "unknown",
      "snippet": None,
      "symbol_ref": None,
      "origin": "unknown",
  }


def test_interpretation_include_from_include_dir(store):
  store.upsert_package(
      _package("local:cpppkg",
               "cpppkg",
               language="cpp",
               cmake_targets=("mylib::foo",),
               cmake_origin="manifest"))
  store.upsert_symbol(
      _symbol("local:cpppkg|Foo",
              "local:cpppkg",
              "include/pkg/h.hpp",
              1,
              2,
              name="Foo",
              language="cpp"))
  result = SourceFetcher(store).fetch("local:cpppkg|Foo")
  interp = result["interpretation"]
  assert interp["kind"] == "include"
  assert interp["snippet"] == "#include <pkg/h.hpp>"
  assert interp["symbol_ref"] == "pkg/h.hpp"
  assert interp["origin"] == "derived"


def test_interpretation_mixed_package_cpp_symbol_in_python_package(store):
  """Per-symbol dispatch: a C++ symbol in a Python-primary mixed
  package gets the include form, not the package-primary unknown."""
  store.upsert_package(
      _package("local:fasttree",
               "fasttree",
               language="python",
               import_roots=("fasttree",),
               import_origin="manifest"))
  store.upsert_symbol(
      _symbol("local:fasttree|Shape",
              "local:fasttree",
              "include/fasttree/shape.hpp",
              1,
              2,
              name="Shape",
              language="cpp"))
  store.put_file("local:fasttree", "include/fasttree/shape.hpp", "class Shape {};\n")
  result = SourceFetcher(store).fetch("local:fasttree|Shape")
  assert result["interpretation"] == {
      "kind": "include",
      "snippet": "#include <fasttree/shape.hpp>",
      "symbol_ref": "fasttree/shape.hpp",
      "origin": "derived",
  }


def test_interpretation_include_cc_symbol_unknown(store):
  store.upsert_package(
      _package("local:cpppkg",
               "cpppkg",
               language="cpp",
               cmake_targets=("mylib::foo",),
               cmake_origin="manifest"))
  store.upsert_symbol(
      _symbol("local:cpppkg|go", "local:cpppkg", "src/impl.cc", 1, 2, name="go"))
  result = SourceFetcher(store).fetch("local:cpppkg|go")
  assert result["interpretation"] == {
      "kind": "unknown",
      "snippet": None,
      "symbol_ref": None,
      "origin": "unknown",
  }


def test_link_and_invocation_shapes(store):
  store.upsert_package(
      _package("local:pypkg",
               "pypkg",
               import_roots=("pypkg",),
               import_origin="derived",
               script_names={"tool": "pypkg.cli:main"}))
  store.upsert_symbol(
      _symbol("local:pypkg|f", "local:pypkg", "pypkg/mod.py", 1, 2, name="f"))
  result = SourceFetcher(store).fetch("local:pypkg|f")
  block = result["package"]
  assert block["link"] is None
  assert block["invocation"]["scripts"] == {"tool": "pypkg.cli:main"}
  store.upsert_package(
      _package("local:cpppkg",
               "cpppkg",
               language="cpp",
               cmake_targets=("mylib::foo",),
               cmake_origin="manifest"))
  store.upsert_symbol(
      _symbol("local:cpppkg|Foo", "local:cpppkg", "include/pkg/h.hpp", 1, 2,
              name="Foo"))
  cpp_result = SourceFetcher(store).fetch("local:cpppkg|Foo")
  cpp_block = cpp_result["package"]
  assert cpp_block["link"]["cmake"] == ["mylib::foo"]
  assert cpp_block["link"]["origin"] == "manifest"
  assert cpp_block["invocation"] is None
