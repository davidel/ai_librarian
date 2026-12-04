"""Parent-side executor for the libclang isolation boundary.

Runs one ``ParseRequest`` per freshly spawned child process. The
parent never loads libclang: the child (parsing/worker.serve) builds
its own session. Liveness is heartbeat-based — the poll loop resets
its silence deadline on every heartbeat, so a slow legitimate parse of
a huge repo is never interrupted; the last heartbeat names the batch
the child was working on, so a hang is diagnosable, not just
detectable.

Every failure mode — crash (process death / pipe error), exception
(pickled Reply from worker.serve), hang (idle silence) — is
normalized to a ``ParseFailure`` so the pipeline can fall back to the
per-file rescue ladder exactly as it does when clang is down.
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


def _name(batch):
  """Human name of the last heartbeat batch for failure details."""
  if not batch:
    return "startup (no batch parsed yet)"
  return ", ".join(batch[:3]) + ("..." if len(batch) > 3 else "")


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

  _RECV = 1.0  # max seconds blocked per recv poll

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
    deadline = time.monotonic() + self._idle_timeout_s
    reply = None
    try:
      while True:
        # Deadline-aware poll: never block past the idle deadline, so a
        # short idle timeout still fires promptly.
        remaining = deadline - time.monotonic()
        poll_s = min(self._RECV, remaining) if remaining > 0 else 0.0
        if parent_conn.poll(poll_s):
          try:
            message = parent_conn.recv()
          except (EOFError, OSError, ValueError):
            break  # pipe died with the child: crash path below
          if isinstance(message, Reply):
            reply = message
            break
          # Heartbeat: ("hb", tus_done, batch_files) from worker.serve.
          self.last_batch = message[2]
          deadline = time.monotonic() + self._idle_timeout_s
          continue
        if not process.is_alive():
          # A dying child may still have the reply in flight.
          if parent_conn.poll(1.0):
            try:
              message = parent_conn.recv()
            except (EOFError, OSError):
              message = None
            if isinstance(message, Reply):
              reply = message
              break
          break
        if time.monotonic() >= deadline:
          process.terminate()
          detail = (f"no progress for {self._idle_timeout_s:g}s; "
                    f"last: {_name(self.last_batch)}")
          return failure(REASON_HANG, detail)
      if reply is None:
        # The pipe can close (EOF) before the child finishes exiting;
        # reap it first so the exit code is authoritative.
        process.join(5)
        exitcode = process.exitcode
        if exitcode is not None and exitcode < 0:
          detail = f"child killed by signal {-exitcode}"
        else:
          detail = f"child died, exitcode={exitcode}"
        return failure(REASON_CRASH, detail)
      return reply
    finally:
      if process.is_alive():
        process.terminate()
        # Reap the terminated child so it cannot linger as a zombie.
        process.join(5)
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
