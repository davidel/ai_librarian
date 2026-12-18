"""Cross-TU same-name definitions survive the definition fold (e2e).

Two TUs defining ``::main`` in different files are distinct entities
libclang's USR cannot tell apart — the fold used to keep only the
lexically-first row, dropping the other file's coordinates and
misreporting that file as zero-symbol. Both definitions must reach the
store as distinct entries (``main``, ``main#2``), each with its own
coordinates. The single-definition fold contract (header decl rows
collapse onto their defining row) is guarded too.

Public surface only: the pipeline API and the store.
"""

import json
import os

from ai_librarian.indexer.pipeline import IndexPipeline
from ai_librarian.models import PackageRecord

from .conftest import FakeLLM


def _write(root, rel, content):
  full = os.path.join(root, *rel.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(content)


def _package(package_id, workspace):
  return PackageRecord(
      package_id=package_id,
      name=package_id,
      version="v1",
      language="cpp",
      origin_type="local",
      root_folder_name=workspace,
  )


def _gateway():
  from ai_librarian.config.loader import load_config
  from ai_librarian.llm.gateway import LLMGateway

  transport = FakeLLM(model="m1")
  summary = {
      "summary": "s",
      "parameters_desc": {},
      "returns_desc": "",
      "keywords": [],
  }
  for _ in range(64):
    transport.queue("m1", json.dumps(summary))
  config = load_config(environ={}, overrides={"llm": {"indexer_llm": {"model": "m1"}}})
  profile = config.llm_profile("indexer_llm")
  profile.embedding["dimension"] = FakeLLM.FAKE_DIM
  return LLMGateway(profile,
                    transports=[transport],
                    retry_min_wait_s=0.1,
                    retry_max_wait_s=1.0)


def _run(store, package_id, root, clang_session):
  return IndexPipeline(store,
                       _gateway(),
                       _package(package_id, "ws"),
                       root,
                       clang_session=clang_session,
                       web_searcher=None,
                       websearch_config={
                           "policy": "fallback"
                       }).run()


def _symbols(store, package_id):
  return [r for r in store.scan("symbol") if r.get("package_id") == package_id]


def test_cross_tu_same_name_definitions_both_reach_store(clang, index_store, tmp_path):
  root = os.path.join(str(tmp_path), "ws")
  os.makedirs(root)
  # Two standalone programs: same qualified name, different bodies.
  _write(root, "tool_a/main.cc", "int main() { return 1; }\n")
  _write(root, "tool_b/main.cc", "int main() { return 2; }\n")
  stats = _run(index_store, "local:fold-e2e", root, clang)
  # Both files survive the fold: neither is misreported as zero-symbol.
  assert stats["zero_symbol_files"] == {}
  mains = sorted((r for r in _symbols(index_store, "local:fold-e2e")
                  if r["qualified_name"].startswith("main")),
                 key=lambda r: r["qualified_name"])
  assert [r["qualified_name"] for r in mains] == ["main", "main#2"]
  assert sorted(r["coordinates"]["relative_path"] for r in mains) == [
      "tool_a/main.cc", "tool_b/main.cc"
  ]


def test_cross_tu_same_name_entries_carry_own_coordinates(clang, index_store, tmp_path):
  root = os.path.join(str(tmp_path), "ws")
  os.makedirs(root)
  _write(root, "tool_a/main.cc", "int main() { return 1; }\n")
  _write(root, "tool_b/main.cc", "int main() { return 2; }\n")
  _run(index_store, "local:fold-coords", root, clang)
  by_path = {
      r["coordinates"]["relative_path"]: r
      for r in _symbols(index_store, "local:fold-coords")
      if r["qualified_name"].startswith("main")
  }
  assert by_path["tool_a/main.cc"]["coordinates"]["start_line"] == 1
  assert by_path["tool_b/main.cc"]["coordinates"]["start_line"] == 1
  assert by_path["tool_a/main.cc"]["symbol_id"] != \
      by_path["tool_b/main.cc"]["symbol_id"]


def test_single_definition_per_file_still_folds_decls_to_def(clang, index_store,
                                                             tmp_path):
  root = os.path.join(str(tmp_path), "ws")
  os.makedirs(root)
  # Header decl + TU definition: the original fold contract. The decl
  # row in the header must not shadow the defining row.
  _write(root, "util.h", "int helper();\n")
  _write(root, "util.cc", "int helper() { return 7; }\n")
  stats = _run(index_store, "local:fold-decl", root, clang)
  assert stats["zero_symbol_files"] == {}
  hits = [
      r for r in _symbols(index_store, "local:fold-decl")
      if r["qualified_name"] == "helper"
  ]
  assert len(hits) == 1
  assert hits[0]["coordinates"]["relative_path"] == "util.cc"
  assert hits[0]["coordinates"]["start_line"] == 1
