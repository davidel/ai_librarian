"""Manifest-first scope: declared surfaces decide what gets indexed.

These tests drive the real pipeline over tmp workspaces and assert
only on public surfaces — run stats and the persisted index
contents. No adapter or stage internals are touched.
"""

import json
import os

import pytest

from ai_librarian.config.loader import load_config
from ai_librarian.indexer.pipeline import IndexPipeline
from ai_librarian.indexer.source_loader import load_source
from ai_librarian.llm.gateway import LLMGateway
from ai_librarian.llm.transport import FakeLLM
from ai_librarian.models import PackageRecord
from ai_librarian.storage.sqlite_store import SQLiteIndexStore

_SUMMARY = {
    "summary": "s",
    "parameters_desc": {
        "x": "a value"
    },
    "returns_desc": "r",
    "keywords": ["kw"]
}


def _write(root, relpath, content):
  full = os.path.join(root, *relpath.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(content)


def _queue_summaries(transport, count, model="m1"):
  for _ in range(count):
    transport.queue(model, json.dumps(dict(_SUMMARY)))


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


@pytest.fixture
def store(tmp_path):
  s = SQLiteIndexStore(uri=str(tmp_path / "index.db"),
                       embedding_dimension=FakeLLM.FAKE_DIM)
  yield s
  s.close()


def _package(package_id, name, language):
  return PackageRecord(
      package_id=package_id,
      name=name,
      version="v1",
      language=language,
      languages=[language],
      origin_type="local",
      root_folder_name=name,
  )


def _indexed_paths(store, package_id, candidates):
  return {rel for rel in candidates if store.get_file(package_id, rel) is not None}


def _run(store, transport, tmp_path, pkg_dir, language):
  loaded = load_source(str(pkg_dir), source_roots=[str(tmp_path)], store=store)
  _queue_summaries(transport, 40)
  package = _package(loaded.package.package_id, loaded.package.name, language)
  pipeline = IndexPipeline(store,
                           _gateway(transport),
                           package,
                           loaded.workspace_path,
                           manifests=loaded.manifests)
  stats = pipeline.run()
  return stats, loaded.package.package_id


@pytest.fixture
def transport():
  return FakeLLM()


def test_python_manifest_scope_excludes_undeclared_file(store, transport, tmp_path):
  pkg = tmp_path / "mypkg"
  _write(
      str(pkg), "pyproject.toml", '[build-system]\nrequires = ["setuptools"]\n\n'
      "[project]\nname = \"mypkg\"\nversion = \"0.1\"\n\n"
      "[tool.setuptools]\npackages = [\"mypkg\"]\n")
  _write(str(pkg), "mypkg/__init__.py", "")
  _write(str(pkg), "mypkg/core.py", "def helper():\n  return 1\n")
  _write(str(pkg), "scripts/tool.py", "def stray():\n  return 2\n")
  stats, package_id = _run(store, transport, tmp_path, pkg, "python")
  assert stats["scope_source"] == "manifest"
  assert stats["scope_files"] == 2
  assert stats["scope_excluded"] >= 1
  paths = _indexed_paths(store, package_id, ["mypkg/core.py", "scripts/tool.py"])
  assert "scripts/tool.py" not in paths
  assert "mypkg/core.py" in paths


def test_python_no_manifest_falls_back_to_tree_walk(store, transport, tmp_path):
  pkg = tmp_path / "bare"
  _write(str(pkg), "bare/__init__.py", "")
  _write(str(pkg), "bare/core.py", "def helper():\n  return 1\n")
  stats, package_id = _run(store, transport, tmp_path, pkg, "python")
  assert stats["scope_source"] == "fallback"
  paths = _indexed_paths(store, package_id, ["bare/core.py"])
  assert "bare/core.py" in paths


def test_sv_filelist_scope_excludes_unlisted_file(store, transport, tmp_path):
  pkg = tmp_path / "rtl"
  _write(str(pkg), "rtl/top.sv", "module top;\n  leaf u_leaf ();\nendmodule\n")
  _write(str(pkg), "rtl/leaf.sv", "module leaf;\nendmodule\n")
  _write(str(pkg), "dv/tb.sv", "module tb_extra;\nendmodule\n")
  _write(str(pkg), "rtl/top.f", "+incdir+rtl\nrtl/top.sv\nrtl/leaf.sv\n")
  stats, package_id = _run(store, transport, tmp_path, pkg, "sv")
  assert stats["scope_source"] == "manifest"
  paths = _indexed_paths(store, package_id, ["rtl/top.sv", "dv/tb.sv"])
  assert "dv/tb.sv" not in paths
  assert "rtl/top.sv" in paths
  assert stats["scope_excluded"] >= 1
