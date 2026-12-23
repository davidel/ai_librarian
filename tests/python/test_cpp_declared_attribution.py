"""IndexPipeline C++ declaration-attribution e2e (public API only).

A C++ package includes an external header (``<apifoo/aphostap>``) and
calls ``Apfoo::greet()``; a real ClangSession parses the package and a
compile_commands.json supplies the sysroot. Declaration evidence must
attribute the call to lane root ``cpp:apifoo`` with the declared path
as the API string — not to the namespace spelling ``Apfoo`` and not to
zero (absence). The include is unresolvable (no local source), so the
root lands in the websearch lane with its real API list.
"""

import json
import os
from types import SimpleNamespace

import pytest

from ai_librarian.indexer.pipeline import IndexPipeline
from ai_librarian.llm.gateway import LLMGateway
from ai_librarian.llm.transport import FakeLLM
from ai_librarian.models import PackageRecord
from ai_librarian.parsing.cpp.clang_session import ClangSession, ClangUnavailable
from ai_librarian.storage.sqlite_store import SQLiteIndexStore


class _SentinelSearcher:
  """Websearch lane stand-in: records attempts, returns no results."""

  def __init__(self):
    self.queries = []

  def search(self, query, max_results=5):
    self.queries.append(query)
    return []


@pytest.fixture
def store(tmp_path):
  s = SQLiteIndexStore(uri=str(tmp_path / "index.db"),
                       embedding_dimension=FakeLLM.FAKE_DIM)
  yield s
  s.close()


@pytest.fixture
def clang():
  session = ClangSession()
  try:
    session.toolchain_prefix()
  except ClangUnavailable as exc:
    pytest.skip(f"libclang unavailable: {exc}")
  return session


@pytest.fixture
def apifoo_sysroot(tmp_path):
  """A tiny external ecosystem: <apifoo/aphostap> declares Apfoo::greet.

  Bracket includes against a real sysroot dir are the EXTERNAL case the
  reverse include index is built from; a quoted include would classify
  INTERNAL (package files) and never reach the index.
  """
  sysroot = tmp_path / "sysroot"
  (sysroot / "apifoo").mkdir(parents=True)
  (sysroot / "apifoo" / "aphostap").write_text("#pragma once\n"
                                               "namespace Apfoo {\n"
                                               "int greet();\n"
                                               "}\n")
  return str(sysroot)


def _package(package_id, workspace):
  return PackageRecord(
      package_id=package_id,
      name=package_id,
      version="v1",
      language="cpp",
      origin_type="local",
      root_folder_name=workspace,
  )


def _write(root, rel, content):
  full = os.path.join(root, *rel.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(content)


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
  for _ in range(8):
    transport.queue("m1", json.dumps(summary))
  config = load_config(environ={}, overrides={"llm": {"indexer_llm": {"model": "m1"}}})
  profile = config.llm_profile("indexer_llm")
  profile.embedding["dimension"] = FakeLLM.FAKE_DIM
  return LLMGateway(profile,
                    transports=[transport],
                    retry_min_wait_s=0.1,
                    retry_max_wait_s=1.0)


def test_declared_home_wins_over_spelling(store, clang, tmp_path, apifoo_sysroot):
  root = os.path.join(str(tmp_path), "ws")
  os.makedirs(root)
  _write(
      root, "pkg.cpp", "#include <apifoo/aphostap>\n"
      "namespace {\n"
      "void caller() {\n"
      "  (void)Apfoo::greet();\n"
      "}\n"
      "}\n")
  # compile_commands.json carries the sysroot so the wrapper TU resolves
  # <apifoo/aphostap>; discovery finds it at the package root ("auto").
  _write(
      root, "compile_commands.json",
      json.dumps([{
          "directory": root,
          "arguments": ["clang++", "-std=c++17", "-isystem", apifoo_sysroot, "pkg.cpp"],
          "file": "pkg.cpp",
      }]))
  searcher = _SentinelSearcher()
  stats = IndexPipeline(store,
                        _gateway(),
                        _package("local:pkg-declared", "ws"),
                        root,
                        compile_commands="auto",
                        clang_session=clang,
                        web_searcher=searcher,
                        websearch_config=SimpleNamespace(policy="fallback",
                                                         max_unknown_apis=8)).run()
  # Declaration evidence existed and attributed through the index.
  assert stats["declared_edges"] >= 1
  assert stats["attributed_calls"] >= 1
  # Declared home wins over the namespace spelling: the API groups
  # under the include's lane root, NOT under a bare ``Apfoo`` root.
  usage = stats["usage_surface"]
  assert "cpp:apifoo" in usage, usage
  assert "Apfoo::greet" in usage["cpp:apifoo"]["apis"]
  assert "Apfoo" not in usage
  # The lane saw the root with its real API list.
  assert stats["websearch_lanes"]["cpp:apifoo"] == "websearch"


def test_cpp_root_with_apis_goes_per_api(store, clang, tmp_path, apifoo_sysroot,
                                         monkeypatch):
  """Fork A of the per-API websearch plan: a C++ root whose usage
  surface carries attributed APIs goes through the per-API lane (not
  the zero-API fallback) — one search with the cpp-stripped query
  shape, one LLM summary, one global record."""
  root = os.path.join(str(tmp_path), "ws")
  os.makedirs(root)
  _write(
      root, "pkg.cpp", "#include <apifoo/aphostap>\n"
      "namespace {\n"
      "void caller() {\n"
      "  (void)Apfoo::greet();\n"
      "}\n"
      "}\n")
  _write(
      root, "compile_commands.json",
      json.dumps([{
          "directory": root,
          "arguments": ["clang++", "-std=c++17", "-isystem", apifoo_sysroot, "pkg.cpp"],
          "file": "pkg.cpp",
      }]))

  class _RecordingSearcher:
    """Records issued queries, returns one fixed hit."""

    def __init__(self):
      self.queries = []
      self.hits = [{"title": "apifoo docs", "url": "https://docs.example/apifoo"}]

    def search(self, query, max_results=5):
      self.queries.append(query)
      return self.hits

  searcher = _RecordingSearcher()
  original = LLMGateway.chat_json

  def patched(self, prompt, **kwargs):
    if "External API:" in prompt:
      return {"summary": "Apfoo::greet greets the caller"}
    return original(self, prompt, **kwargs)

  monkeypatch.setattr(LLMGateway, "chat_json", patched)
  stats = IndexPipeline(store,
                        _gateway(),
                        _package("local:pkg-declared", "ws"),
                        root,
                        compile_commands="auto",
                        clang_session=clang,
                        web_searcher=searcher,
                        fetch_url_fn=lambda url: "int greet();",
                        websearch_config=SimpleNamespace(policy="fallback",
                                                         max_unknown_apis=8,
                                                         max_searches_per_root=5,
                                                         cache_ttl_s=0)).run()
  # Per-API lane fired with the cpp-stripped query (not "cpp:apifoo ...").
  assert searcher.queries == ["apifoo C++ Apfoo::greet reference documentation"
                             ], searcher.queries
  # One global per-API record with the LLM summary.
  hit = store.get("symbol", "websearch:api:cpp:apifoo:Apfoo::greet")
  assert hit is not None
  assert hit["summary"] == "Apfoo::greet greets the caller"
  assert stats["websearch_summaries"] == 1
  # The per-package findings snapshot carries the joined key.
  findings = store.get("symbol", "pkg:local:pkg-declared:websearch_findings")
  assert "cpp:apifoo|Apfoo::greet" in findings
