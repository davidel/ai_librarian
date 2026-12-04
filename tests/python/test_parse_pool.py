"""Tests for the persistent spawn pool (P2b) and its loop child.

The pool leases M long-lived ``serve_loop`` children; one request in
flight per child. Behavior matrix runs on a fake spawner (no real
processes), mirroring the executor suite: scripts reply with
heartbeats + Reply, a ``_DIE`` script simulates a mid-request child
death. The real-spawn path gets one skip-guarded test proving child
reuse across requests through the public ``worker.serve_loop`` entry.
Only public entry points are used — no module-internals poking.
"""

import concurrent.futures
import multiprocessing
import threading
import time

import pytest

from ai_librarian.parsing.executor import ParseExecutor
from ai_librarian.parsing.pool import ParseWorkerPool
from ai_librarian.parsing.proto import (
    REASON_CRASH,
    REASON_EXCEPTION,
    REASON_HANG,
    ParseOutcome,
    ParseRequest,
    failure,
    success,
)

#: Script sentinel: the child dies mid-request (no Reply, dead pipe).
_DIE = object()


class _FakeLoopProcess:
  """Models a persistent ``serve_loop`` child against scripted replies.

  Each received request pops the next script from the list; scripts
  run on a daemon thread (mirroring a real child whose messages race
  the parent's watchdog). ``None`` (the pool's EOF sentinel) ends the
  loop with exitcode 0; ``_DIE`` closes the pipe and "crashes".
  """

  def __init__(self, scripts, conn):
    self._scripts = list(scripts)
    self._conn = conn
    self.exitcode = None
    self.terminated = False
    self._thread = threading.Thread(target=self._run, daemon=True)
    self._thread.start()

  def _run(self):
    try:
      while True:
        request = self._conn.recv()
        if request is None:  # EOF sentinel from ParseWorkerPool.close
          self.exitcode = 0
          return
        script = self._scripts.pop(0) if self._scripts else _DIE
        if script is _DIE:
          self._conn.close()
          self.exitcode = -11
          return
        script(request, self._conn)
    except (EOFError, OSError):
      self.exitcode = -11

  def is_alive(self):
    if self.terminated:
      return False
    return self.exitcode is None and self._thread.is_alive()

  def terminate(self):
    self.terminated = True
    self.exitcode = -9

  def join(self, timeout=None):
    self._thread.join(timeout=timeout)


def _loop_spawner(batches):
  """Spawner handing the Nth spawned child the Nth script list.

  Returns ``(spawner, calls)``; ``calls`` counts spawns so tests can
  assert child reuse vs. respawn.
  """
  calls = {"n": 0}
  lock = threading.Lock()

  def spawner(request, conn):
    with lock:
      index = calls["n"]
      calls["n"] += 1
    scripts = batches[min(index, len(batches) - 1)]
    return _FakeLoopProcess(scripts, conn)

  return spawner, calls


def _outcome():
  return ParseOutcome(symbols=[],
                      resolve_events=[],
                      imports_by_file={},
                      parse_time_s=0.1,
                      backend="clang-session",
                      tus_parsed=1,
                      files_covered=1)


def _reply_script(label=""):
  """A script that heartbeats once and replies with success."""

  def script(request, conn):
    conn.send(("hb", 1, [label or "one.h"]))
    conn.send(success(_outcome()))

  return script


def _request(root="/does/not/matter"):
  return ParseRequest(package_root=root, files=None, texts_by_rel=None, cache_dir=None)


def test_pool_serves_two_requests_on_one_child():
  spawner, calls = _loop_spawner([[_reply_script("a.h"), _reply_script("b.h")]])
  pool = ParseWorkerPool(size=1, idle_timeout_s=30, spawner=spawner)
  try:
    first = pool.run(_request())
    second = pool.run(_request())
    assert first.failure is None and second.failure is None
    assert calls["n"] == 1  # one child, two requests
  finally:
    pool.close()


def test_pool_respawns_after_mid_request_crash():
  spawner, calls = _loop_spawner([[_reply_script("a.h"), _DIE], [_reply_script("c.h")]])
  pool = ParseWorkerPool(size=1, idle_timeout_s=30, spawner=spawner)
  try:
    assert pool.run(_request()).failure is None
    dead = pool.run(_request())
    assert dead.failure.reason == REASON_CRASH
    respawned = pool.run(_request())
    assert respawned.failure is None
    assert calls["n"] == 2  # fresh child after the crash
  finally:
    pool.close()


def test_pool_respawns_after_hang():

  def hang(request, conn):
    time.sleep(10)  # silence beyond the idle deadline

  spawner, calls = _loop_spawner([[_reply_script("a.h"), hang], [_reply_script("c.h")]])
  pool = ParseWorkerPool(size=1, idle_timeout_s=0.05, spawner=spawner)
  try:
    assert pool.run(_request()).failure is None
    hung = pool.run(_request())
    assert hung.failure.reason == REASON_HANG
    assert pool.run(_request()).failure is None
    assert calls["n"] == 2
  finally:
    pool.close()


def test_pool_keeps_child_after_exception_reply():

  def broken(request, conn):
    conn.send(failure(REASON_EXCEPTION, "template recursion blew up"))

  spawner, calls = _loop_spawner([[_reply_script("a.h"), broken, _reply_script("c.h")]])
  pool = ParseWorkerPool(size=1, idle_timeout_s=30, spawner=spawner)
  try:
    assert pool.run(_request()).failure is None
    bad = pool.run(_request())
    assert bad.failure.reason == REASON_EXCEPTION
    # The child reported its own failure: the interpreter is healthy,
    # so the pool keeps it (no respawn).
    assert pool.run(_request()).failure is None
    assert calls["n"] == 1
  finally:
    pool.close()


def test_pool_serves_two_callers_concurrently():
  started_a = threading.Event()
  started_b = threading.Event()
  crossed = {"a": False, "b": False}

  def script_a(request, conn):
    started_a.set()
    crossed["a"] = started_b.wait(5)
    conn.send(("hb", 1, ["a.h"]))
    conn.send(success(_outcome()))

  def script_b(request, conn):
    started_b.set()
    crossed["b"] = started_a.wait(5)
    conn.send(("hb", 1, ["b.h"]))
    conn.send(success(_outcome()))

  spawner, _calls = _loop_spawner([[script_a], [script_b]])
  pool = ParseWorkerPool(size=2, idle_timeout_s=30, spawner=spawner)
  try:
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
      first = executor.submit(pool.run, _request())
      second = executor.submit(pool.run, _request())
      assert first.result().failure is None
      assert second.result().failure is None
    # Both scripts observed each other mid-request: two children were
    # leased at once (a serialized pool would deadlock these waits).
    assert crossed == {"a": True, "b": True}
  finally:
    pool.close()


def test_pool_run_after_close_raises():
  spawner, _calls = _loop_spawner([[_reply_script()]])
  pool = ParseWorkerPool(size=1, idle_timeout_s=30, spawner=spawner)
  pool.close()
  with pytest.raises(RuntimeError):
    pool.run(_request())


def test_pool_close_is_idempotent():
  spawner, _calls = _loop_spawner([[_reply_script()]])
  pool = ParseWorkerPool(size=1, idle_timeout_s=30, spawner=spawner)
  pool.run(_request())
  pool.close()
  pool.close()  # second close must not raise


def test_pool_matches_executor_for_the_same_request():
  """Pool and one-shot executor normalize the same child script to the
  same Reply (watchdog semantics are shared, not re-implemented)."""
  spawner, _calls = _loop_spawner([[_reply_script("same.h")]])
  pool = ParseWorkerPool(size=1, idle_timeout_s=30, spawner=spawner)
  try:
    pool_reply = pool.run(_request())
  finally:
    pool.close()
  executor = ParseExecutor(idle_timeout_s=30,
                           spawner=_executor_spawner(_reply_script("same.h")))
  executor_reply = executor.run(_request())
  assert pool_reply == executor_reply


def _executor_spawner(script):
  """Executor-style spawner: the script answers ONE request, then the
  child exits (one-shot semantics)."""

  def spawner(request, conn):
    return _OneShotProcess(script, conn)

  return spawner


class _OneShotProcess:
  """One-script variant of the isolation suite's fake process."""

  def __init__(self, script, conn):
    self.exitcode = None
    self.terminated = False
    self._thread = threading.Thread(target=lambda: (script(None, conn), None),
                                    daemon=True)
    self._thread.start()

  def is_alive(self):
    if self.terminated:
      return False
    return self.exitcode is None and self._thread.is_alive()

  def terminate(self):
    self.terminated = True
    self.exitcode = -9

  def join(self, timeout=None):
    self._thread.join(timeout=timeout)


# ---------------------------------------------------------------------------
# Real-spawn smoke: one child serves two requests; spawn counted.
# ---------------------------------------------------------------------------

_SPAWN_COUNT = {"n": 0}
_SPAWN_LOCK = threading.Lock()


def _counting_spawner(request, conn):
  """Real spawn-context child running the PUBLIC worker.serve_loop.

  Top-level so spawn can pickle the target; counts spawns so the test
  can prove reuse without poking pool internals. Signature mirrors the
  pool's ``(request, conn)`` spawner seam.
  """
  ctx = multiprocessing.get_context("spawn")
  process = ctx.Process(target=_pool_loop_entry, args=(conn,))
  with _SPAWN_LOCK:
    _SPAWN_COUNT["n"] += 1
  process.start()
  return process


def _pool_loop_entry(conn):
  from ai_librarian.parsing.worker import serve_loop
  serve_loop(conn)


def _clang_available():
  try:
    from ai_librarian.parsing.clang_ng_backend import ClangBackend
    ClangBackend().index()
    return True
  except Exception:  # noqa: BLE001 — availability probe
    return False


def test_spawned_pool_child_is_reused_across_requests(tmp_path):
  if not _clang_available():
    pytest.skip("libclang unavailable")
  first = tmp_path / "one"
  first.mkdir()
  (first / "alpha.h").write_text("int alpha_fn() { return 1; }\n")
  second = tmp_path / "two"
  second.mkdir()
  (second / "beta.h").write_text("int beta_fn() { return 2; }\n")
  pool = ParseWorkerPool(size=1, idle_timeout_s=60, spawner=_counting_spawner)
  try:
    reply_one = pool.run(_request(str(first)))
    reply_two = pool.run(_request(str(second)))
    assert reply_one.failure is None, reply_one.failure
    assert reply_two.failure is None, reply_two.failure
    assert "alpha_fn" in {s.qualified_name for s in reply_one.outcome.symbols}
    assert "beta_fn" in {s.qualified_name for s in reply_two.outcome.symbols}
    assert _SPAWN_COUNT["n"] == 1  # one child, both requests
  finally:
    pool.close()
