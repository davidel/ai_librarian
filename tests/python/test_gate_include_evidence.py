"""Gate include evidence: build flags, in-tree suffix, clang authority.

These tests drive the real pipeline over tmp workspaces (established
FakeLLM/store/clang fixtures) and assert only on public surfaces —
run stats, the persisted import verdicts, and raised errors. No
gate internals are touched.
"""

import json
import os

import pytest

from ai_librarian.config.loader import load_config
from ai_librarian.indexer.errors import MissingDependenciesError
from ai_librarian.indexer.import_gate import IMPORT_INTERNAL
from ai_librarian.indexer.pipeline import IndexPipeline
from ai_librarian.llm.gateway import LLMGateway
from ai_librarian.llm.transport import FakeLLM
from ai_librarian.models import PackageRecord
from ai_librarian.storage.sqlite_store import SQLiteIndexStore


def _write(root, relpath, content):
  full = os.path.join(root, *relpath.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(content)


def _package(package_id="local:ev", name="ev"):
  return PackageRecord(
      package_id=package_id,
      name=name,
      version="v1",
      language="cpp",
      languages=["cpp"],
      origin_type="local",
      root_folder_name=name,
  )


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


_SUMMARY = {
    "summary": "s",
    "parameters_desc": {
        "x": "a value"
    },
    "returns_desc": "r",
    "keywords": ["kw"]
}


def _queue_summaries(transport, count, model="m1"):
  for _ in range(count):
    transport.queue(model, json.dumps(dict(_SUMMARY)))


def _verdicts(store, package_id="local:ev"):
  return store.get("symbol", f"pkg:{package_id}:imports") or {}


def test_compile_db_include_dir_resolves_bracket_include(store, clang, tmp_path,
                                                         monkeypatch):
  """A bracket include under a compile-DB -I dir is INTERNAL.

  The DB (monkeypatched at the resolver seam, as in the pipeline
  tests) declares the TU with ``-I src``; the header lives under
  ``src/generic/...`` and is included in angle-bracket form.
  """
  import ai_librarian.indexer.parse_stage as parse_stage_module

  root = str(tmp_path)
  _write(root, "src/kernel.cpp", '#include <generic/stage1/dependencies.h>\n'
         "int kernel_fn() { return 1; }\n")
  _write(root, "src/generic/stage1/dependencies.h",
         "#pragma once\ninline int dep_fn() { return 2; }\n")
  entries = [{
      "directory": root,
      "arguments": ["clang++", "-I", "src", "-c", "src/kernel.cpp"],
      "file": "src/kernel.cpp",
  }]
  monkeypatch.setattr(parse_stage_module, "resolve_flag_source", lambda *a, **kw:
                      (entries, "discovered:test"))
  transport = FakeLLM(model="m1")
  _queue_summaries(transport, 8)
  package = _package()
  stats = IndexPipeline(store, _gateway(transport), package, root,
                        clang_session=clang).run()
  verdicts = _verdicts(store)
  assert verdicts["cpp:<generic/stage1/dependencies.h>"][0] == IMPORT_INTERNAL
  assert stats["eliminated_includes"] == []


def test_unique_in_tree_suffix_resolves_and_learns_root(store, clang, tmp_path):
  """No DB: a unique in-tree path resolves, and its prefix is learned.

  Two TUs include different headers under the same in-tree ``src/``
  prefix via angle brackets; the second must resolve through the
  learned root from the first.
  """
  root = str(tmp_path)
  _write(root, "src/a.cpp", '#include <generic/one.h>\nint a_fn() { return 1; }\n')
  _write(root, "src/b.cpp", '#include <generic/two.h>\nint b_fn() { return 2; }\n')
  _write(root, "src/generic/one.h", "#pragma once\ninline int one_fn() { return 1; }\n")
  _write(root, "src/generic/two.h", "#pragma once\ninline int two_fn() { return 2; }\n")
  transport = FakeLLM(model="m1")
  _queue_summaries(transport, 8)
  package = _package()
  stats = IndexPipeline(store,
                        _gateway(transport),
                        package,
                        root,
                        clang_session=clang,
                        compile_commands="off").run()
  verdicts = _verdicts(store)
  assert verdicts["cpp:<generic/one.h>"][0] == IMPORT_INTERNAL
  assert verdicts["cpp:<generic/two.h>"][0] == IMPORT_INTERNAL
  assert stats["eliminated_includes"] == []


def test_ambiguous_suffix_stays_external(store, clang, tmp_path):
  """Two in-tree homes for one suffix: no guess, run fails fast."""
  root = str(tmp_path)
  _write(root, "a/main.cpp", '#include <shared/dep.h>\nint main_fn() { return 1; }\n')
  _write(root, "x/shared/dep.h", "#pragma once\ninline int x_fn() { return 1; }\n")
  _write(root, "y/shared/dep.h", "#pragma once\ninline int y_fn() { return 2; }\n")
  transport = FakeLLM(model="m1")
  _queue_summaries(transport, 8)
  package = _package()
  with pytest.raises(MissingDependenciesError):
    IndexPipeline(store,
                  _gateway(transport),
                  package,
                  root,
                  clang_session=clang,
                  compile_commands="off").run()


def test_dead_branch_include_is_eliminated_not_fatal(store, clang, tmp_path):
  """A structural include clang eliminated is recorded, not fatal.

  The TU guards the include behind a false macro; the session parse
  (with flags) never sees it, so the gate tolerates it and reports
  it in ``eliminated_includes`` instead of failing the run.
  """
  root = str(tmp_path)
  _write(
      root, "main.cpp", "#ifdef NEVER_DEFINED_MACRO\n"
      '#include <ghost/missing.h>\n'
      "#endif\n"
      "int main_fn() { return 1; }\n")
  transport = FakeLLM(model="m1")
  _queue_summaries(transport, 8)
  package = _package()
  stats = IndexPipeline(store, _gateway(transport), package, root,
                        clang_session=clang).run()
  assert stats["eliminated_includes"] == [["main.cpp", "<ghost/missing.h>"]]
  # The spelling keeps its ladder verdict (EXTERNAL — nothing in the
  # package provides it); only the fatality is removed, and that is
  # what ``eliminated_includes`` audits.
  verdicts = _verdicts(store)
  assert verdicts["cpp:<ghost/missing.h>"][0] == "EXTERNAL"


def test_missing_core_include_still_fails_without_session_evidence(
    store, clang, tmp_path):
  """A live include of a nowhere file still fails (no session cover)."""
  root = str(tmp_path)
  _write(root, "main.cpp", '#include <ghost/missing.h>\nint main_fn() { return 1; }\n')
  transport = FakeLLM(model="m1")
  _queue_summaries(transport, 8)
  package = _package()
  with pytest.raises(MissingDependenciesError):
    IndexPipeline(store, _gateway(transport), package, root, clang_session=clang).run()
