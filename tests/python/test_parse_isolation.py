"""Tests for the libclang isolation boundary (P2a).

The contract: a package in (ParseRequest), walked plain data out
(ParseOutcome). Zero shared state — the parent never loads libclang;
the child builds its own session. Crash, exception, and hang
(idle-silence) all normalize to ParseFailure, and the pipeline falls
back to the per-file rescue ladder.

Executor behavior is faked via the injected ``spawner`` (no real
processes); the real spawn path gets one smoke test. Only public
entry points are used — no module-internals poking.
"""

import ast
import os
import pickle
import subprocess
import sys
import threading
import time

import pytest

from ai_librarian.parsing.cpp.clang_ng_backend import ClangUnavailable
from ai_librarian.parsing.executor import ParseExecutor
from ai_librarian.parsing.proto import (
    REASON_CRASH,
    REASON_EXCEPTION,
    REASON_HANG,
    ParseOutcome,
    ParseRequest,
    failure,
    success,
)


class _FakeProcess:
  """Models the process-like surface the executor observes.

  The scripted behavior runs on a daemon thread started by the
  spawner — mirroring a real spawned child whose messages arrive
  concurrently with the parent's poll loop. When the script returns,
  the fake "exits" with its scripted exitcode (crash scripts never
  send a Reply); a hang script stays alive until terminate().
  """

  def __init__(self, script, conn, exitcode=0):
    self._script = script
    self._conn = conn
    self._default_exitcode = exitcode
    self.exitcode = None
    self.terminated = False
    self._thread = threading.Thread(target=self._run, daemon=True)
    self._thread.start()

  def _run(self):
    self._script(self, self._conn)
    if not self.terminated:
      self.exitcode = self._default_exitcode

  def is_alive(self):
    if self.terminated:
      return False
    return self.exitcode is None and self._thread.is_alive()

  def terminate(self):
    self.terminated = True
    self.exitcode = -9

  def join(self, timeout=None):
    self._thread.join(timeout=timeout)


def _spawner_of(script, exitcode=0):
  """Spawner stub: launches ``script`` on a thread with the real conn."""

  def spawner(request, conn):
    return _FakeProcess(script, conn, exitcode=exitcode)

  return spawner


def _outcome():
  return ParseOutcome(symbols=[],
                      resolve_events=[],
                      imports_by_file={},
                      parse_time_s=0.1,
                      backend="clang-session",
                      tus_parsed=1,
                      files_covered=1)


def test_executor_success_reply_roundtrip():

  def script(proc, conn):
    conn.send(("hb", 1, ["detail/one.h"]))
    conn.send(success(_outcome()))

  executor = ParseExecutor(idle_timeout_s=30, spawner=_spawner_of(script))
  reply = executor.run(_request())
  assert reply.outcome == _outcome()
  assert reply.failure is None
  assert executor.last_batch == ["detail/one.h"]


def test_executor_crash_without_reply_maps_to_crash():

  def script(proc, conn):
    conn.send(("hb", 1, ["detail/two.h"]))
    conn.close()  # abrupt child-style death: EOF, no Reply ever

  executor = ParseExecutor(idle_timeout_s=30, spawner=_spawner_of(script, exitcode=1))
  reply = executor.run(_request())
  assert reply.failure.reason == REASON_CRASH
  assert "exitcode=1" in reply.failure.detail
  assert executor.last_batch == ["detail/two.h"]


def test_executor_silent_child_is_terminated_and_reports_last_batch():

  def script(proc, conn):
    conn.send(("hb", 1, ["detail/wedge.h"]))
    time.sleep(10)  # silence beyond the idle deadline

  executor = ParseExecutor(idle_timeout_s=0.05, spawner=_spawner_of(script))
  reply = executor.run(_request())
  assert reply.failure.reason == REASON_HANG
  assert "no progress" in reply.failure.detail
  assert "detail/wedge.h" in reply.failure.detail


def test_executor_exception_reply_maps_to_failure():

  def script(proc, conn):
    conn.send(failure(REASON_EXCEPTION, "template recursion blew up"))

  executor = ParseExecutor(idle_timeout_s=30, spawner=_spawner_of(script))
  reply = executor.run(_request())
  assert reply.failure.reason == REASON_EXCEPTION
  assert "template recursion" in reply.failure.detail


def test_executor_never_blocks_past_idle_deadline():

  def script(proc, conn):
    time.sleep(10)  # silence from the very start

  executor = ParseExecutor(idle_timeout_s=0.05, spawner=_spawner_of(script))
  reply = executor.run(_request())
  assert reply.failure.reason == REASON_HANG
  assert "startup" in reply.failure.detail
  assert reply.failure.detail.endswith("no batch parsed yet)")


def test_serve_wraps_exceptions_as_failure_reply():

  class _BoomSession:
    pass

  reply = None  # replaced below; keeps the block shapable
  # serve() with a request whose root does not exist raises inside
  # parse_package (ClangUnavailable family) and must come back as an
  # exception Reply, never out of serve().
  bad = ParseRequest(package_root=str(_tmp_pkg("missing-root")),
                     files=None,
                     texts_by_rel=None,
                     cache_dir=None)
  try:
    reply = _serve(bad)
  except Exception as exc:  # pragma: no cover - serve must not raise
    pytest.fail(f"serve raised instead of replying: {exc}")
  assert reply.failure is not None
  assert reply.failure.reason == REASON_EXCEPTION


def test_worker_main_debug_entry_reports_failure(monkeypatch, tmp_path):
  request = ParseRequest(package_root=str(tmp_path / "nope"),
                         files=None,
                         texts_by_rel=None,
                         cache_dir=None)
  request_file = tmp_path / "request.pickle"
  with open(request_file, "wb") as handle:
    pickle.dump(request, handle)
  proc = subprocess.run(
      [sys.executable, "-m", "ai_librarian.parsing.worker",
       str(request_file)],
      capture_output=True,
      text=True,
      check=False,
  )
  assert proc.returncode == 1
  assert "FAILED [exception]" in proc.stderr


def _serve(request):
  from ai_librarian.parsing.worker import serve
  return serve(request)


def _tmp_pkg(name):
  import tempfile
  return os.path.join(tempfile.gettempdir(), name)


def test_proto_module_imports_nothing_from_clang_or_parsing():
  src = _read("ai_librarian/parsing/proto.py")
  tree = ast.parse(src)
  imported = _imported_names(tree)
  assert not any(name == "clang" or name.startswith("clang.") for name in imported)
  assert not any(name.startswith("ai_librarian.parsing") for name in imported)


def test_worker_module_imports_stay_in_allowlist():
  src = _read("ai_librarian/parsing/worker.py")
  tree = ast.parse(src)
  top = _top_level_imports(tree)
  allowed = {
      "pickle", "sys", "ai_librarian.parsing.cpp.clang_session",
      "ai_librarian.parsing.proto"
  }
  assert top <= allowed, f"unexpected worker imports: {sorted(top - allowed)}"


def test_executor_module_never_touches_clang():
  src = _read("ai_librarian/parsing/executor.py")
  tree = ast.parse(src)
  imported = _imported_names(tree)
  assert not any(name == "clang" or name.startswith("clang.") for name in imported)


def test_cpp_package_without_clang_session_refuses_to_index(tmp_path):
  """A C++ package needs real declaration evidence to be indexed.

  Structural spelling-only parsing cannot provide it, so the pipeline
  must refuse up front rather than silently degrade. Behavioural: the
  public entry point raises, no internals inspected.
  """
  from ai_librarian.indexer.errors import IndexingError
  from ai_librarian.indexer.pipeline import IndexPipeline
  from ai_librarian.storage.sqlite_store import SQLiteIndexStore

  root = tmp_path / "cpppkg"
  root.mkdir()
  (root / "mod.cpp").write_text("int f() { return 1; }\n", encoding="utf-8")
  package = _package("local:cpppkg", "cpppkg", language="cpp")
  with pytest.raises(IndexingError, match="requires libclang"):
    IndexPipeline(SQLiteIndexStore(":memory:"), _gateway(), package, str(root)).run()


def test_parse_stage_rescues_a_file_through_the_runner(tmp_path, monkeypatch):
  """The per-file rescue ladder re-enters the same parse runner.

  Driven through the stage's public `run()` surface: the session
  executor is captured (empty coverage, no real spawn) and a fake
  parse pool records the rescue `ParseRequest`, replying with a
  success outcome built from the real C++ adapter.
  """
  import ai_librarian.indexer.parse_stage as parse_stage_module
  from ai_librarian.indexer.parse_stage import ParseStage
  from ai_librarian.indexer.run_state import RunState
  from ai_librarian.parsing.base import get_adapter
  from ai_librarian.parsing.proto import ParseOutcome, success

  # Macro-opened namespace: the structural parse is suspect, so the
  # adapter must invoke the rescue hook to get semantic symbols.
  source = "#define NS namespace\nNS {\nint f() { return 1; }\n}\n"
  target = tmp_path / "mod.cpp"
  target.write_text(source, encoding="utf-8")
  seen = []

  class _EmptySessionExecutor(ParseExecutor):

    def run(self, request):
      return success(
          ParseOutcome(symbols=(),
                       resolve_events=(),
                       imports_by_file={},
                       parse_time_s=0.0,
                       backend="libclang",
                       tus_parsed=0,
                       files_covered=()))

  monkeypatch.setattr(parse_stage_module, "ParseExecutor", _EmptySessionExecutor)

  class _RecordingPool:

    def run(self, request):
      seen.append(request)
      adapter = get_adapter("mod.cpp")()
      symbols = adapter.extract_file(request.files[0],
                                     request.texts_by_rel[request.files[0]],
                                     package_root=request.package_root).symbols
      return success(
          ParseOutcome(symbols=symbols,
                       resolve_events=(),
                       imports_by_file={request.files[0]: ()},
                       parse_time_s=0.0,
                       backend="libclang",
                       tus_parsed=1,
                       files_covered={request.files[0]}))

  stage = ParseStage(_package("local:rescue", "rescue", language="cpp"),
                     str(tmp_path),
                     _NullStore(),
                     clang_session=object(),
                     parse_pool=_RecordingPool(),
                     compile_commands="off")
  results = stage.run(RunState())
  assert seen, "the rescue must go through the runner"
  rescue_request = seen[-1]
  assert rescue_request.files == ["mod.cpp"]
  assert rescue_request.texts_by_rel == {"mod.cpp": source}
  assert "mod.cpp" in results
  # The rescued outcome's symbols are what the runner returned.
  assert results["mod.cpp"].symbols


def _package(package_id, name, language="python", version="v1"):
  from ai_librarian.models import PackageRecord
  return PackageRecord(package_id=package_id,
                       name=name,
                       version=version,
                       language=language,
                       origin_type="local",
                       root_folder_name=name)


def _gateway():
  """Minimal real gateway; the C++ refusal happens before any LLM call."""
  from ai_librarian.config.loader import load_config
  from ai_librarian.llm.gateway import LLMGateway
  from ai_librarian.llm.transport import FakeLLM
  config = load_config(environ={}, overrides={"llm": {"indexer_llm": {"model": "m1"}}})
  profile = config.llm_profile("indexer_llm")
  profile.embedding["dimension"] = FakeLLM.FAKE_DIM
  return LLMGateway(profile, transports=[FakeLLM()])


class _NullStore:
  """Store stub: the rescue path only writes per-file stamps."""

  def set(self, kind, key, blob):
    pass

  def put_file(self, package_id, relative_path, text):
    pass


def _read(dotted):
  import ai_librarian
  root = os.path.dirname(ai_librarian.__file__)
  with open(os.path.join(root, *dotted.split("/")[1:]), encoding="utf-8") as h:
    return h.read()


def _imported_names(tree):
  names = []
  for node in ast.walk(tree):
    if isinstance(node, ast.Import):
      names.extend(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
      module = node.module or ""
      names.append(module)
  return names


def _top_level_imports(tree):
  names = []
  for node in tree.body:
    if isinstance(node, ast.Import):
      names.extend(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
      names.append(node.module or "")
  return set(names)


def _request():
  return ParseRequest(package_root="/does/not/matter",
                      files=None,
                      texts_by_rel=None,
                      cache_dir=None)


def _clang_available():
  try:
    from ai_librarian.parsing.cpp.clang_ng_backend import ClangBackend
    ClangBackend().index()
    return True
  except ClangUnavailable:
    return False


def test_spawned_child_parses_a_real_package(tmp_path):
  if not _clang_available():
    pytest.skip("libclang unavailable")
  root = tmp_path / "tinylib"
  root.mkdir()
  (root / "alpha.h").write_text("int alpha_fn() { return 1; }\n")
  (root / "beta.h").write_text('#include "alpha.h"\n')
  request = ParseRequest(package_root=str(root),
                         files=None,
                         texts_by_rel=None,
                         cache_dir=None)
  executor = ParseExecutor(idle_timeout_s=60)
  reply = executor.run(request)
  assert reply.failure is None, reply.failure
  outcome = reply.outcome
  names = {s.qualified_name for s in outcome.symbols}
  assert "alpha_fn" in names
  assert outcome.tus_parsed >= 1


def test_spawned_child_honors_flag_groups_across_the_wire(tmp_path):
  if not _clang_available():
    pytest.skip("libclang unavailable")
  root = tmp_path / "tinylib"
  root.mkdir()
  (root / "gated.h").write_text("#ifdef VIA_WIRE\n"
                                "int gated_fn() { return 1; }\n"
                                "#endif\n")
  request = ParseRequest(package_root=str(root),
                         files=None,
                         texts_by_rel=None,
                         cache_dir=None,
                         flag_groups=((("-DVIA_WIRE=1",), ()),))
  executor = ParseExecutor(idle_timeout_s=60)
  reply = executor.run(request)
  assert reply.failure is None, reply.failure
  names = {s.qualified_name for s in reply.outcome.symbols}
  assert "gated_fn" in names


def test_serve_returns_outcome_for_existing_package(tmp_path):
  if not _clang_available():
    pytest.skip("libclang unavailable")
  root = tmp_path / "tinylib"
  root.mkdir()
  (root / "alpha.h").write_text("int alpha_fn() { return 1; }\n")
  request = ParseRequest(package_root=str(root),
                         files=None,
                         texts_by_rel=None,
                         cache_dir=None)
  reply = _serve(request)
  assert reply.failure is None
  names = {s.qualified_name for s in reply.outcome.symbols}
  assert "alpha_fn" in names
