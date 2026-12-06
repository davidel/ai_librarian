"""Parent-side executor for the libclang isolation boundary.

Runs one ``ParseRequest`` per freshly spawned child process. The
parent never loads libclang: the child (parsing/worker.serve) builds
its own session. Liveness is heartbeat-based — the poll loop resets
its silence deadline on every heartbeat, so a slow legitimate parse of
a huge repo is never interrupted; the last heartbeat names the batch
the child was working on, so a hang is diagnosable, not just
detectable.

Every failure mode — crash, hang, exception, parse-fatal — is handled
by the parent without taking down the whole run. The child's reply
is plain data (pickled): ParseResult or failure reason + detail.

Data flow:

  parent builds ParseRequest{file paths, flag_groups, cache_dir}
  -> spawn child via multiprocessing.Process
  -> child runs worker.serve(request, conn) -> builds its own
     ClangBackend/ClangSession (dependency-injected, never received
     over the wire — unpicklable by design)
  -> child parses + walks package closure
  -> child sends Reply{outcome or failure} over pipe
  -> parent receives Reply, extracts outcome, sends it downstream

Why a fresh child per parse (not a pool): libclang's translation unit
state is heavy and not safely reusable across unrelated files. The
worker pool (pool.py) amortizes boot across multiple requests, but
this executor is the one-shot fallback used when no pool is wired.

Why the parent never loads libclang: libclang has global state and
can't be safely initialized in the parent then forked to children.
The `spawn` start method guarantees a clean interpreter in the child
that builds its own backend from scratch.

Why heartbeat-based liveness: a slow parse of a huge repo could take
minutes. A fixed timeout would kill legitimate work. Heartbeats let
the child say "still working on batch N" so the parent can diagnose
hangs by batch name rather than just detecting silence.

Every failure mode — crash (process death / pipe error), exception
(pickled Reply from worker.serve), hang (idle silence) — is
normalized to a ``ParseFailure`` so the pipeline can fall back to the
per-file rescue ladder exactly as it does when clang is down.

The watchdog loop itself lives in ``watch_for_reply`` and is shared
with the persistent pool (parsing/pool.py), so both runners enforce
identical silence semantics.
"""

import multiprocessing
import sys
import time

from ai_librarian.parsing.proto import (
    REASON_CRASH,
    REASON_HANG,
    Reply,
    failure,
)

#: Seconds of silence (no heartbeat) before a child is considered hung.
DEFAULT_IDLE_TIMEOUT_S = 120.0

#: Max seconds blocked per recv poll; the loop re-checks the deadline
#: at least this often so a short idle timeout still fires promptly.
RECV_POLL_S = 1.0


def _name(batch):
  """Human name of the last heartbeat batch for failure details."""
  if not batch:
    return "startup (no batch parsed yet)"
  return ", ".join(batch[:3]) + ("..." if len(batch) > 3 else "")


class WatchState:
  """Diagnostics of a watched child (the batch it last reported)."""

  def __init__(self):
    #: Batch files from the last heartbeat, kept for diagnostics.
    self.last_batch = None


def watch_for_reply(process, conn, idle_timeout_s, state=None):
  """Poll one child for its Reply under the idle watchdog.

  Args:
    process: process-like handle (``is_alive``/``terminate``/``join``/
      ``exitcode``); the caller owns its lifecycle afterwards.
    conn: parent-side Connection carrying heartbeats and the Reply
      (either half of a duplex pipe, or the read half of a one-shot
      pipe).
    idle_timeout_s: seconds of NO heartbeat before the child counts
      as hung. Total runtime is unbounded — only silence kills.
    state: optional WatchState to update with heartbeats; a fresh one
      is created (and returned via ``.last_batch`` on the failure
      detail) when omitted.

  Returns:
    tuple ``(reply, watch_failure)`` — exactly one side is set:
    a normal Reply (any reason, including the child's own
    exception/crash self-report), or a parent-detected hang /
    dead-pipe crash failure. The caller decides the child's fate.
  """
  state = state or WatchState()
  deadline = time.monotonic() + idle_timeout_s
  while True:
    # Deadline-aware poll: never block past the idle deadline.
    remaining = deadline - time.monotonic()
    poll_s = min(RECV_POLL_S, remaining) if remaining > 0 else 0.0
    if conn.poll(poll_s):
      try:
        message = conn.recv()
      except (EOFError, OSError, ValueError):
        break  # pipe died with the child: crash path below
      if isinstance(message, Reply):
        return message, None
      # Heartbeat: ("hb", tus_done, batch_files) from worker.serve.
      state.last_batch = message[2]
      deadline = time.monotonic() + idle_timeout_s
      continue
    if not process.is_alive():
      # A dying child may still have the reply in flight.
      if conn.poll(1.0):
        try:
          message = conn.recv()
        except (EOFError, OSError):
          message = None
        if isinstance(message, Reply):
          return message, None
      break
    if time.monotonic() >= deadline:
      detail = (f"no progress for {idle_timeout_s:g}s; "
                f"last: {_name(state.last_batch)}")
      return None, failure(REASON_HANG, detail)
  # The pipe can close (EOF) before the child finishes exiting; reap
  # it first so the exit code is authoritative.
  process.join(5)
  exitcode = process.exitcode
  if exitcode is not None and exitcode < 0:
    detail = f"child killed by signal {-exitcode}"
  else:
    detail = f"child died, exitcode={exitcode}"
  return None, failure(REASON_CRASH, detail)


def terminate_and_reap(process):
  """Kill a child that is still alive and reap it (no zombie)."""
  if process.is_alive():
    process.terminate()
    process.join(5)


class ParseExecutor:
  """Runs one ParseRequest in a spawned child; idle-watchdogged.

  Args:
    idle_timeout_s: Seconds of NO heartbeat before the child is
      terminated and the request fails as a hang. Total runtime is
      unbounded — only silence kills.
    spawner: Optional callable ``(request, conn) -> process-like``;
      used by tests to fake crash/hang/exception deterministically
      without real processes. Defaults to a real spawn-context
      process.
  """

  def __init__(self, idle_timeout_s=DEFAULT_IDLE_TIMEOUT_S, spawner=None):
    self._idle_timeout_s = float(idle_timeout_s)
    self._spawner = spawner
    #: Batch files from the last heartbeat, kept for diagnostics.
    self.last_batch = None

  def run(self, request):
    """Execute one request; returns the child's Reply.

    A pickled Reply arrives on the pipe for success, exception, and
    crash alike; crash additionally arrives as process death with no
    (or a partial) message.
    """
    self.last_batch = None
    parent_conn, child_conn = multiprocessing.Pipe(duplex=False)
    process = self._start(request, child_conn)
    state = WatchState()
    try:
      reply, watch_failure = watch_for_reply(process, parent_conn, self._idle_timeout_s,
                                             state)
      self.last_batch = state.last_batch
      if watch_failure is not None:
        return watch_failure
      return reply
    finally:
      terminate_and_reap(process)
      parent_conn.close()
      child_conn.close()

  def _start(self, request, conn):
    """Launch the child via the injected spawner or a real spawn."""
    if self._spawner is not None:
      return self._spawner(request, conn)
    ctx = multiprocessing.get_context("spawn")
    process = ctx.Process(target=_child_main, args=(request, conn))
    process.start()
    return process


def _child_main(request, conn):
  """Spawned-child entry: run worker.serve, exit nonzero on failure.

  The reply itself is sent by serve(); this wrapper only guarantees
  the process exits with a code the parent can interpret.
  """
  from ai_librarian.parsing.worker import serve
  reply = serve(request, conn)
  conn.close()  # flush + close: parent's poll/recv sees EOF cleanly
  sys.exit(0 if reply.failure is None else 1)
