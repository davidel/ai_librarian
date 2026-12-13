"""compile-db fallback + flag-source run-stats (public API only).

Exercises `IndexPipeline.run()`'s compile-db observability contract:
`compile_db_fallbacks` (per degradation `(reason, detail)`) and
`flag_source` ("discovered:…"/"generated:…"/"heuristic"/"off").
"""

import json
import os

import pytest

from ai_librarian.indexer.pipeline import IndexPipeline
from ai_librarian.llm.transport import FakeLLM
from ai_librarian.models import PackageRecord
from ai_librarian.parsing.executor import ParseExecutor
from ai_librarian.parsing.proto import ParseRequest
from ai_librarian.storage.sqlite_store import SQLiteIndexStore

__all__ = []


def _write(root, rel, content):
  full = os.path.join(root, *rel.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(content)


def _package(package_id, name, language="cpp"):
  return PackageRecord(
      package_id=package_id,
      name=name,
      version="v1",
      language=language,
      origin_type="local",
      root_folder_name=name,
  )


def _gateway(transport):
  from ai_librarian.config.loader import load_config
  from ai_librarian.llm.gateway import LLMGateway

  config = load_config(environ={}, overrides={"llm": {"indexer_llm": {"model": "m1"},}})
  profile = config.llm_profile("indexer_llm")
  profile.embedding["dimension"] = FakeLLM.FAKE_DIM
  return LLMGateway(profile,
                    transports=[transport],
                    retry_min_wait_s=0.1,
                    retry_max_wait_s=1.0)


def _queue_summaries(transport, count):
  summary = {"summary": "s", "parameters_desc": {}, "returns_desc": "", "keywords": []}
  for _ in range(count):
    transport.queue("m1", json.dumps(summary))


@pytest.fixture
def store(tmp_path):
  s = SQLiteIndexStore(uri=str(tmp_path / "index.db"),
                       embedding_dimension=FakeLLM.FAKE_DIM)
  yield s
  s.close()


def test_run_reports_fallbacks_and_flag_source(store, clang, tmp_path):
  """Resolver miss (no build files, no generator → generate-failed):
  warned at point of occurrence, reported on the run stats."""
  root = os.path.join(str(tmp_path), "ws")
  _write(root, "a.cpp", "int a_fn() { return 1; }\n")
  package = _package("local:fgfb", "fgfb")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  _queue_summaries(transport, 4)
  pipeline = IndexPipeline(store,
                           gateway,
                           package,
                           str(tmp_path),
                           compile_commands="auto",
                           clang_session=clang)
  stats = pipeline.run()
  assert stats["flag_source"] == "heuristic"
  # The resolver scopes to the workspace (the package's parent), so the
  # generation attempt — and its failure detail — target the workspace.
  assert stats["compile_db_fallbacks"] == [("generate-failed",
                                            os.path.realpath(str(tmp_path)))]
  assert store.get("symbol", "local:fgfb|a_fn") is not None


def test_run_reports_flag_source_off(store, clang, tmp_path):
  """mode=off: flag_source="off", zero fallbacks, parse still good."""
  root = os.path.join(str(tmp_path), "ws")
  _write(root, "a.cpp", "int a_fn() { return 1; }\n")
  package = _package("local:fgoff", "fgoff")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  _queue_summaries(transport, 4)
  stats = IndexPipeline(store,
                        gateway,
                        package,
                        str(tmp_path),
                        compile_commands="off",
                        clang_session=clang).run()
  assert stats["flag_source"] == "off"
  assert stats["compile_db_fallbacks"] == []
  assert store.get("symbol", "local:fgoff|a_fn") is not None


def test_run_reports_flag_source_discovered(store, clang, tmp_path):
  """A usable discovered DB wins: flag_source carries its provenance
  and no fallback event is recorded."""
  root = os.path.join(str(tmp_path), "ws")
  _write(root, "a.cpp", "int a_fn() { return 1; }\n")
  # Discovery scopes to the workspace: the DB sits at the workspace
  # level and its entry anchors a workspace-relative TU.
  _write(
      str(tmp_path), "compile_commands.json",
      json.dumps([{
          "directory": str(tmp_path),
          "arguments": ["clang++", "-DFROM_DB=1", "-c", "ws/a.cpp"],
          "file": "ws/a.cpp",
      }]))
  package = _package("local:fgdisc", "fgdisc")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  _queue_summaries(transport, 4)
  stats = IndexPipeline(store,
                        gateway,
                        package,
                        str(tmp_path),
                        compile_commands="auto",
                        clang_session=clang).run()
  assert stats["flag_source"].startswith("discovered:")
  assert stats["compile_db_fallbacks"] == []
  assert store.get("symbol", "local:fgdisc|a_fn") is not None


def test_parse_request_flags_schema_wire_field():
  """The wire contract carries the schema tag: positional construction
  stays valid (defaults), and the worker hop forwards it."""
  request = ParseRequest(package_root="/ws",
                         files=["a.cpp"],
                         texts_by_rel=None,
                         cache_dir=None,
                         flag_groups=(("-", ()),),
                         flags_schema="cdb-v1")
  assert request.flags_schema == "cdb-v1"
  # Defaults keep every pre-existing construction form valid.
  assert ParseRequest(package_root="/ws", files=["a.cpp"]).flags_schema is None
  assert ParseRequest(package_root="/ws",
                      files=["a.cpp"],
                      texts_by_rel=None,
                      cache_dir=None,
                      flag_groups=None).flags_schema is None


def test_run_tags_db_flag_request_with_schema(store, clang, tmp_path, monkeypatch):
  """Pipeline-level: a request whose flags came from the DB carries
  flags_schema="cdb-v1"; heuristic mode leaves it None."""
  import ai_librarian.indexer.parse_stage as parse_stage_module
  root = os.path.join(str(tmp_path), "ws")
  _write(root, "a.cpp", "int a_fn() { return 1; }\n")
  package = _package("local:fgschema", "fgschema")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  _queue_summaries(transport, 4)
  captured = {}

  class _CaptureExecutor(ParseExecutor):
    """Public-subclass capture of the session ParseRequest."""

    def run(self, request):
      captured["request"] = request
      return super().run(request)

  monkeypatch.setattr(parse_stage_module, "ParseExecutor", _CaptureExecutor)
  _write(
      str(tmp_path), "compile_commands.json",
      json.dumps([{
          "directory": str(tmp_path),
          "arguments": ["clang++", "-DFROM_DB=1", "-c", "ws/a.cpp"],
          "file": "ws/a.cpp",
      }]))
  IndexPipeline(store,
                gateway,
                package,
                str(tmp_path),
                compile_commands="auto",
                clang_session=clang).run()
  request = captured["request"]
  assert request.flag_groups is not None
  assert request.flags_schema == "cdb-v1"


def test_run_heuristic_request_has_no_schema(store, clang, tmp_path, monkeypatch):
  """Heuristic mode (resolver → None): flags_schema stays None."""
  import ai_librarian.indexer.parse_stage as parse_stage_module
  root = os.path.join(str(tmp_path), "ws")
  _write(root, "a.cpp", "int a_fn() { return 1; }\n")
  package = _package("local:fgnoschema", "fgnoschema")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  _queue_summaries(transport, 4)
  captured = {}

  class _CaptureExecutor(ParseExecutor):
    """Public-subclass capture of the session ParseRequest."""

    def run(self, request):
      captured["request"] = request
      return super().run(request)

  monkeypatch.setattr(parse_stage_module, "ParseExecutor", _CaptureExecutor)
  IndexPipeline(store,
                gateway,
                package,
                str(tmp_path),
                compile_commands="auto",
                clang_session=clang).run()
  request = captured["request"]
  assert request.flag_groups is None
  assert request.flags_schema is None


def _captured_schema(store, clang, tmp_path, monkeypatch, package_id, **extra):
  """Run one cpp package and return the captured ParseRequest schema."""
  import ai_librarian.indexer.parse_stage as parse_stage_module
  root = os.path.join(str(tmp_path), "ws")
  _write(root, "a.cpp", "int a_fn() { return 1; }\n")
  package = _package(package_id, package_id)
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  _queue_summaries(transport, 4)
  captured = {}

  class _CaptureExecutor(ParseExecutor):

    def run(self, request):
      captured["request"] = request
      return super().run(request)

  monkeypatch.setattr(parse_stage_module, "ParseExecutor", _CaptureExecutor)
  IndexPipeline(store,
                gateway,
                package,
                str(tmp_path),
                compile_commands="auto",
                clang_session=clang,
                **extra).run()
  return captured["request"]


def test_cmake_env_tags_heuristic_schema_with_env_digest(store, clang, tmp_path,
                                                         monkeypatch):
  """Configure-env lever: a non-empty env_cmake_env tags the heuristic
  schema with +env-<digest> so caches partition away from no-env runs."""
  env = {"CMAKE_PREFIX_PATH": "/stubs", "FETCHCONTENT_SOURCE_DIR_DCPL": "/env/src/dcpl"}
  request = _captured_schema(store,
                             clang,
                             tmp_path,
                             monkeypatch,
                             "local:envschema",
                             env_cmake_env=env)
  assert request.flag_groups is None
  assert request.flags_schema is not None
  assert request.flags_schema.startswith("heuristic+env-")
  # Different env content → different digest (re-partition, no reuse).
  changed = _captured_schema(store,
                             clang,
                             tmp_path,
                             monkeypatch,
                             "local:envschema2",
                             env_cmake_env={"CMAKE_PREFIX_PATH": "/other"})
  assert changed.flags_schema != request.flags_schema
  # Empty env keeps the legacy None tag.
  plain = _captured_schema(store,
                           clang,
                           tmp_path,
                           monkeypatch,
                           "local:envschema3",
                           env_cmake_env={})
  assert plain.flags_schema is None


if __name__ == "__main__":  # pragma: no cover
  raise SystemExit(pytest.main([__file__]))
