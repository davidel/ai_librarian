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

from ai_librarian.parsing.clang_ng_backend import ClangUnavailable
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

# ---------------------------------------------------------------------------
# Executor: fake spawner (no real processes), idle watchdog, crash mapping.
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# worker.serve: exception → failure reply; heartbeat wiring.
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Boundary tripwires: proto stays dependency-free; worker imports stay
# tame; executor never touches clang; the parent's parse stage wires
# the executor through the public constructor.
# ---------------------------------------------------------------------------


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
      "pickle", "sys", "ai_librarian.parsing.clang_session",
      "ai_librarian.parsing.proto"
  }
  assert top <= allowed, f"unexpected worker imports: {sorted(top - allowed)}"


def test_executor_module_never_touches_clang():
  src = _read("ai_librarian/parsing/executor.py")
  tree = ast.parse(src)
  imported = _imported_names(tree)
  assert not any(name == "clang" or name.startswith("clang.") for name in imported)


def test_pipeline_constructs_executor_for_clang_packages():
  # Public surface only: IndexPipeline signature carries the knobs, and
  # the parse stage module wires ParseExecutor + ParseRequest.
  import inspect

  from ai_librarian.indexer.pipeline import IndexPipeline
  params = inspect.signature(IndexPipeline.__init__).parameters
  assert "parse_idle_timeout_s" in params
  assert "parse_pool" in params
  src = _read("ai_librarian/indexer/pipeline.py")
  assert "ParseExecutor(" in src
  assert "ParseRequest(" in src


def test_pipeline_rescue_goes_through_the_parse_runner():
  """The per-file rescue hook is wired to the same runner as the
  package session (executor or pool) — never a parent-side backend."""
  import inspect

  from ai_librarian.indexer.pipeline import IndexPipeline
  params = inspect.signature(IndexPipeline.__init__).parameters
  assert "clang_session" in params
  src = _read("ai_librarian/indexer/pipeline.py")
  # The adapter is constructed with the pipeline's rescue hook.
  assert "adapter_cls(rescue_fn=self._rescue_parse)" in src
  # The rescue itself sends a ParseRequest through _run_parse.
  assert "def _rescue_parse(" in src
  assert "self._run_parse(request)" in src
  # No adapter anywhere receives a live session: the session object
  # only flows to the pipeline ctor and the system-include probe.
  assert "clang_session=self._clang_session" not in src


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


# ---------------------------------------------------------------------------
# Real-spawn smoke test (bundled libclang, skip-guarded like the other
# clang tests) plus an in-child serve() happy path.
# ---------------------------------------------------------------------------


def _clang_available():
  try:
    from ai_librarian.parsing.clang_ng_backend import ClangBackend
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
