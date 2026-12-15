"""Namespacing pins: exact IDs and verdicts for every language.

One row per scenario: how qualified names and symbol IDs are built,
how import spellings are classified by the gate ladder, and how
file-relative spellings resolve. Every assertion goes through public
entry points (adapter instances, `IndexPipeline.run`,
`SQLiteIndexStore` reads) — never underscore-prefixed internals.
"""

import json
import os

from ai_librarian.config.loader import load_config
from ai_librarian.indexer.errors import MissingDependenciesError
from ai_librarian.indexer.pipeline import IndexPipeline
from ai_librarian.llm.gateway import LLMGateway
from ai_librarian.llm.transport import FakeLLM
from ai_librarian.models import PackageRecord
from ai_librarian.parsing.adapters import ensure_adapters_registered
from ai_librarian.parsing.cpp.cpp_adapter import CppAdapter
from ai_librarian.parsing.python.python_adapter import PythonAdapter
from ai_librarian.parsing.sv.sv_adapter import SvAdapter
from ai_librarian.storage.sqlite_store import SQLiteIndexStore

_SUMMARY = {
    "summary": "summary text",
    "parameters_desc": {
        "x": "a value"
    },
    "returns_desc": "r",
    "keywords": ["kw"],
}


def _write(root, relpath, content):
  full = os.path.join(str(root), *relpath.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(content)
  return full


def _gateway(transport, model="m1"):
  config = load_config(environ={},
                       overrides={
                           "llm": {
                               "indexer_llm": {
                                   "model": model
                               },
                               "query_llm": {
                                   "model": model
                               },
                           }
                       })
  profile = config.llm_profile("indexer_llm")
  profile.embedding["dimension"] = FakeLLM.FAKE_DIM
  return LLMGateway(profile,
                    transports=[transport],
                    retry_min_wait_s=0.1,
                    retry_max_wait_s=1.0)


def _package(package_id="local:pkg",
             name="pkg",
             language="python",
             languages=None,
             version="v1",
             import_roots=()):
  return PackageRecord(
      package_id=package_id,
      name=name,
      version=version,
      language=language,
      languages=languages,
      origin_type="local",
      root_folder_name=name,
      import_roots=import_roots,
  )


def _queue_summaries(transport, count, model="m1"):
  for _ in range(count):
    transport.queue(model, json.dumps(dict(_SUMMARY)))


def _run(tmp_path,
         package,
         files,
         *,
         queue=24,
         store=None,
         gate_kw=None,
         clang_session=None):
  """Index `files` under tmp_path/ws. Returns (store, stats, error)."""
  ensure_adapters_registered()
  ws = tmp_path / "ws"
  ws.mkdir(parents=True, exist_ok=True)
  for rel, text in files.items():
    _write(ws, rel, text)
  if store is None:
    store = SQLiteIndexStore(uri=str(tmp_path / "index.db"),
                             embedding_dimension=FakeLLM.FAKE_DIM)
  transport = FakeLLM(model="m1")
  _queue_summaries(transport, queue)
  extra = dict(gate_kw or {})
  if clang_session is not None:
    extra["clang_session"] = clang_session
  pipeline = IndexPipeline(store, _gateway(transport), package, str(ws), **extra)
  try:
    stats = pipeline.run()
    return store, stats, None
  except MissingDependenciesError as exc:
    return store, None, exc
  except Exception as exc:  # harness surfaces any pipeline failure
    return store, None, exc


def _names(adapter, rel, root):
  content = (root / rel).read_text(encoding="utf-8")
  result = adapter.extract_file(rel, content, str(root))
  return {s.qualified_name for s in result.symbols}


def _local(adapter, rel):
  return set(adapter.local_module_names(rel, str(adapter.package_root)))


def _imports_record(store, package_id):
  return store.get("symbol", f"pkg:{package_id}:imports") or {}


def _verdicts(store, package_id, stats=None):
  """{verdict_key: [verdict, target]} from stats or the persisted map."""
  if stats is not None:
    raw = stats.get("import_mapping") or {}
  else:
    raw = _imports_record(store, package_id)
  return {key: _norm(value) for key, value in raw.items()}


def _norm(verdict):
  if isinstance(verdict, (list, tuple)):
    return [verdict[0], verdict[1] if len(verdict) > 1 else None]
  return [verdict, None]


# ---------------------------------------------------------------------------
# N-series: naming (module_prefix + qualified name + symbol id)
# ---------------------------------------------------------------------------


def test_n1_python_src_layout_and_init_collapse(tmp_path):
  _write(tmp_path, "src/pkg/foo/bar/mod.py", "def helper():\n  pass\n")
  _write(tmp_path, "src/pkg/foo/bar/__init__.py", "def top():\n  pass\n")
  adapter = PythonAdapter(str(tmp_path))
  assert adapter.detected_roots[1] == "derived"
  assert "pkg.foo.bar.mod.helper" in _names(adapter, "src/pkg/foo/bar/mod.py", tmp_path)
  assert "pkg.foo.bar.top" in _names(adapter, "src/pkg/foo/bar/__init__.py", tmp_path)


def test_n2_python_duplicated_container_collapses(tmp_path):
  _write(tmp_path, "httpx/httpx/_client.py", "def get():\n  pass\n")
  _write(tmp_path, "pyproject.toml", '[project]\nname = "httpx"\n')
  adapter = PythonAdapter(str(tmp_path))
  names = _names(adapter, "httpx/httpx/_client.py", tmp_path)
  assert "httpx._client.get" in names
  assert "httpx.httpx._client.get" not in names


def test_n3_cpp_declared_names(tmp_path):
  _write(
      tmp_path, "include/ns/cls.h",
      "#pragma once\nnamespace ns {\nclass Cls {\n public:\n"
      "  void m();\n};\n}  // namespace ns\n")
  _write(tmp_path, "src/cls.cpp",
         '#include "ns/cls.h"\nnamespace ns {\nvoid Cls::m() {}\n}  // namespace ns\n')
  adapter = CppAdapter(str(tmp_path))
  assert adapter.module_prefix("src/cls.cpp") == ""
  names = _names(adapter, "src/cls.cpp", tmp_path)
  # Structural walk names the out-of-line definition without the
  # namespace prefix; declared-file attribution (libclang) restores
  # `ns::Cls::m` in the pipeline — pinned exactly in
  # test_cpp_declared_attribution.
  assert "Cls.m" in names, names
  assert not any(name.startswith("src.") for name in names), names


def test_n4_sv_declared_names_not_paths(tmp_path):
  _write(
      tmp_path, "verif/x/y.sv", "package core_pkg;\n"
      "  function int f(); return 1; endfunction\n"
      "endpackage\n")
  adapter = SvAdapter(str(tmp_path))
  names = _names(adapter, "verif/x/y.sv", tmp_path)
  assert "core_pkg::f" in names
  assert not any("verif" in name for name in names)


def test_n5_empty_tree_every_language(tmp_path):
  empty = tmp_path / "empty"
  empty.mkdir()
  for cls in (PythonAdapter, CppAdapter, SvAdapter):
    assert cls(str(empty)).detected_roots == ((), "unknown")


# ---------------------------------------------------------------------------
# L-series: verdict ladder / lanes
# ---------------------------------------------------------------------------


def test_l1_python_verdicts(tmp_path):
  store, _, error = _run(
      tmp_path,
      _package(),
      {
          "pkg/__init__.py": "",
          "pkg/mod.py": "def helper():\n  pass\n",
          "pkg/user.py": ("import os\n"
                          "from pkg.mod import helper\n"
                          "import acme_missing.sub\n"
                          "\n\ndef go():\n  return helper()\n"),
          "pyproject.toml": '[project]\nname = "pkg"\n',
      },
  )
  try:
    assert error is not None
    verdicts = _verdicts(store, "local:pkg")
    assert verdicts.get("python:pkg.mod") == ["INTERNAL", None]
    assert verdicts.get("python:os") == ["KNOWN", None]
    assert verdicts.get("python:acme_missing.sub") == [
        "EXTERNAL_UNRESOLVABLE", "acme_missing.sub"
    ]
  finally:
    store.close()


def test_l2_cpp_include_chains(tmp_path, clang):
  files = {
      "include/foo/helper.h": "inline int h() { return 1; }\n",
      "include/foo/user.h": ('#include "foo/helper.h"\n'
                             "inline int u() { return h(); }\n"),
      "src/main.cpp": ('#include "foo/user.h"\n'
                       "int main() { return u(); }\n"),
  }
  adapter = CppAdapter(str(tmp_path))
  for rel, text in files.items():
    _write(tmp_path, rel, text)
  assert "foo/helper.h" in _local(adapter, "include/foo/helper.h")
  assert "foo/user.h" in _local(adapter, "include/foo/user.h")
  store, stats, error = _run(
      tmp_path,
      _package(package_id="local:clib", name="clib", language="cpp",
               languages=("cpp",)),
      files,
      clang_session=clang,
  )
  try:
    assert error is None
    verdicts = _verdicts(store, "local:clib", stats)
    assert verdicts.get("cpp:foo/helper.h") == ["INTERNAL", None]
    assert verdicts.get("cpp:foo/user.h") == ["INTERNAL", None]
  finally:
    store.close()


def test_l3_sv_package_import_and_builtins(tmp_path):
  store, stats, error = _run(
      tmp_path,
      _package(package_id="local:rtl", name="rtl", language="sv", languages=("sv",)),
      {
          "src/core_pkg.sv": ("package core_pkg;\n"
                              "  function int f(); return 1; endfunction\n"
                              "endpackage\n"),
          "src/top.sv": ("module top;\n"
                         "  import core_pkg::*;\n"
                         "  import std::*;\n"
                         "endmodule\n"),
      },
  )
  try:
    assert error is None
    verdicts = _verdicts(store, "local:rtl", stats)
    assert verdicts.get("sv:core_pkg::*") == ["INTERNAL", None]
    assert verdicts.get("sv:std::*") == ["KNOWN", None]
  finally:
    store.close()


def test_l4_indexed_rung_provider_then_absent(tmp_path):
  store, _, error = _run(
      tmp_path / "a",
      _package(package_id="local:provider", name="acme"),
      {
          "acme/__init__.py": "",
          "acme/api.py": "def go():\n  pass\n",
          "pyproject.toml": '[project]\nname = "acme"\n',
      },
  )
  assert error is None
  try:
    consumer_files = {
        "app.py": ("from acme.api import go\n"
                   "\n\ndef main():\n  return go()\n"),
        "pyproject.toml": '[project]\nname = "consumer"\n',
    }
    store, stats, error = _run(
        tmp_path / "b",
        _package(package_id="local:consumer", name="consumer"),
        consumer_files,
        store=store,
    )
    assert error is None
    verdicts = _verdicts(store, "local:consumer", stats)
    key = next((k for k in verdicts if k.endswith("acme.api")), None)
    assert key is not None
    assert verdicts[key] == ["INTERNAL", "package:acme"]
  finally:
    store.close()

  store2, _, error2 = _run(
      tmp_path / "c",
      _package(package_id="local:consumer", name="consumer"),
      consumer_files,
  )
  try:
    assert error2 is not None
    verdicts2 = _verdicts(store2, "local:consumer")
    key2 = next((k for k in verdicts2 if k.endswith("acme.api")), None)
    assert key2 is not None
    assert verdicts2[key2] == ["EXTERNAL_UNRESOLVABLE", "acme.api"]
  finally:
    store2.close()


def test_l5_three_spellings_one_lane(tmp_path):
  store, _, error = _run(
      tmp_path,
      _package(),
      {
          "app.py": ("import acme_missing.a\n"
                     "import acme_missing.b\n"
                     "import acme_missing.c\n"
                     "\n\ndef main():\n  pass\n"),
          "pyproject.toml": '[project]\nname = "pkg"\n',
      },
      gate_kw={"websearch_config": {
          "policy": "never"
      }},
  )
  try:
    assert error is not None
    verdicts = _verdicts(store, "local:pkg")
    for spelling in ("acme_missing.a", "acme_missing.b", "acme_missing.c"):
      key = next((k for k in verdicts if k.endswith(spelling)), None)
      assert key is not None, verdicts
      assert verdicts[key] == ["EXTERNAL_UNRESOLVABLE", spelling]
  finally:
    store.close()


# ---------------------------------------------------------------------------
# R-series: file-relative resolution ladder
# ---------------------------------------------------------------------------


def test_r1_sv_include_in_verif_dir(tmp_path):
  store, stats, error = _run(
      tmp_path,
      _package(package_id="local:rtl", name="rtl", language="sv", languages=("sv",)),
      {
          "src/top.sv": ('`include "tb_defines.svh"\n'
                         "module top;\nendmodule\n"),
          "verif/direct_tb/tb_defines.svh": "`define W 1\n",
      },
  )
  try:
    assert error is None
    verdicts = _verdicts(store, "local:rtl", stats)
    key = next((k for k in verdicts if "tb_defines" in k), None)
    assert key is not None
    assert verdicts[key] == ["INTERNAL", None]
  finally:
    store.close()


def test_r1_sv_guard_annotation_recorded(tmp_path):
  """The collector annotates guarded includes.

  Annotation only — gate tolerance is deferred until a fixture needs
  it, so the guarded-missing run below still fails the gate; what is
  pinned here is that the spelling is recorded as guarded.
  """
  _write(
      tmp_path, "src/top.sv", "`ifndef SYNT\n`include \"missing_tb.svh\"\n`endif\n"
      "module top;\nendmodule\n")
  adapter = SvAdapter(str(tmp_path))
  content = (tmp_path / "src/top.sv").read_text(encoding="utf-8")
  result = adapter.extract_file("src/top.sv", content, str(tmp_path))
  assert "missing_tb.svh" in result.module_imports.guarded
  plain = adapter.extract_file("src/top.sv",
                               '`include "plain.svh"\nmodule top;\nendmodule\n',
                               str(tmp_path))
  assert "plain.svh" in plain.module_imports.imports["sv_include"]
  assert "plain.svh" not in plain.module_imports.guarded


def test_r1_sv_guarded_missing_is_not_fatal(tmp_path):
  store, stats, error = _run(
      tmp_path,
      _package(package_id="local:rtl", name="rtl", language="sv", languages=("sv",)),
      {
          "src/top.sv": ("`ifndef SYNT\n"
                         '`include "missing_tb.svh"\n'
                         "`endif\n"
                         "module top;\nendmodule\n"),
      },
  )
  try:
    assert error is None
    verdicts = _verdicts(store, "local:rtl", stats)
    key = next((k for k in verdicts if "missing_tb" in k), None)
    assert key is None or verdicts[key] != ["EXTERNAL_UNRESOLVABLE", "missing_tb.svh"]
  finally:
    store.close()


def test_r1_sv_unguarded_missing_is_fatal(tmp_path):
  store, _, error = _run(
      tmp_path,
      _package(package_id="local:rtl", name="rtl", language="sv", languages=("sv",)),
      {
          "src/top.sv": ('`include "missing_tb.svh"\n'
                         "module top;\nendmodule\n"),
      },
  )
  try:
    assert error is not None
    verdicts = _verdicts(store, "local:rtl")
    key = next((k for k in verdicts if "missing_tb" in k), None)
    assert key is not None
    assert verdicts[key] == ["EXTERNAL_UNRESOLVABLE", "missing_tb.svh"]
  finally:
    store.close()


def test_r2_sv_ambiguous_basename_stays_external(tmp_path):
  store, _, error = _run(
      tmp_path,
      _package(package_id="local:rtl", name="rtl", language="sv", languages=("sv",)),
      {
          "src/top.sv": ('`include "shared.svh"\n'
                         "module top;\nendmodule\n"),
          "a/shared.svh": "`define A 1\n",
          "b/shared.svh": "`define B 2\n",
      },
  )
  try:
    assert error is not None
    verdicts = _verdicts(store, "local:rtl")
    key = next((k for k in verdicts if "shared" in k), None)
    assert key is not None
    assert verdicts[key] == ["EXTERNAL_UNRESOLVABLE", "shared.svh"]
  finally:
    store.close()


def test_r2_sv_declared_incdir_wins(tmp_path):
  store, stats, error = _run(
      tmp_path,
      _package(package_id="local:rtl", name="rtl", language="sv", languages=("sv",)),
      {
          "src/top.sv": ('`include "shared.svh"\n'
                         "module top;\nendmodule\n"),
          "a/shared.svh": "`define A 1\n",
          "b/shared.svh": "`define B 2\n",
          "filelist.f": "+incdir+b\n",
      },
  )
  try:
    assert error is None
    verdicts = _verdicts(store, "local:rtl", stats)
    key = next((k for k in verdicts if "shared" in k), None)
    assert key is not None
    assert verdicts[key] == ["INTERNAL", None]
  finally:
    store.close()


def test_r3_sv_escape_rejected(tmp_path):
  store, _, error = _run(
      tmp_path,
      _package(package_id="local:rtl", name="rtl", language="sv", languages=("sv",)),
      {
          "src/top.sv": ('`include "../outside.svh"\n'
                         "module top;\nendmodule\n"),
      },
  )
  try:
    assert error is not None
    verdicts = _verdicts(store, "local:rtl")
    assert any(v == ["EXTERNAL_UNRESOLVABLE", "../outside.svh"]
               for v in verdicts.values()), verdicts
  finally:
    store.close()


def test_r4_cpp_bracket_never_file_relative(tmp_path, clang):
  store, _, error = _run(
      tmp_path,
      _package(package_id="local:clib", name="clib", language="cpp",
               languages=("cpp",)),
      {
          "src/main.cpp": ("#include <eigen3/Eigen/Dense>\n"
                           "int main() { return 0; }\n"),
      },
      clang_session=clang,
  )
  try:
    # Shipped truth: the ecosystem registry knows eigen3, so the run
    # succeeds with KNOWN — and the bracket spelling is never rescued
    # file-relative (there is no such rescue for `<...>` spellings).
    assert error is None
    verdicts = _verdicts(store, "local:clib")
    key = next((k for k in verdicts if "eigen3" in k), None)
    assert key == "cpp:<eigen3/Eigen/Dense>"
    assert verdicts[key] == ["KNOWN", None]
  finally:
    store.close()


def test_r5_external_source_probe(tmp_path):
  from ai_librarian.indexer.import_gate import resolve_external_source

  lookup = tmp_path / "lookup"
  (lookup / "eigen3").mkdir(parents=True)
  assert resolve_external_source("eigen3", [str(lookup)]) is not None
  assert resolve_external_source("eigen3", [str(tmp_path / "absent")]) is None


# ---------------------------------------------------------------------------
# K-series: persistence
# ---------------------------------------------------------------------------


def _symbol_ids(store):
  return sorted(row["symbol_id"]
                for row in store.scan("symbol")
                if "|" in (row.get("symbol_id") or ""))


def test_k1_store_round_trip_by_exact_symbol_id(tmp_path):
  store, _, error = _run(
      tmp_path,
      _package(),
      {
          "pkg/__init__.py": "",
          "pkg/mod.py": "def helper():\n  pass\n",
          "pyproject.toml": '[project]\nname = "pkg"\n',
      },
  )
  try:
    assert error is None
    record = store.get("symbol", "local:pkg|pkg.mod.helper")
    assert record is not None
    assert record["package_id"] == "local:pkg"
    assert record["qualified_name"] == "pkg.mod.helper"
    assert record["symbol_id"].split("|", 1)[0] == record["package_id"]
  finally:
    store.close()


def test_k2_reindex_is_stable(tmp_path):
  files = {
      "pkg/__init__.py": "",
      "pkg/mod.py": "def helper():\n  pass\n",
      "pyproject.toml": '[project]\nname = "pkg"\n',
  }
  store, _, error = _run(tmp_path / "one", _package(), files)
  assert error is None
  ids_first = _symbol_ids(store)
  store.close()
  store2, _, error2 = _run(tmp_path / "two", _package(), files)
  assert error2 is None
  ids_second = _symbol_ids(store2)
  store2.close()
  assert ids_first == ids_second
  assert "local:pkg|pkg.mod.helper" in ids_first
