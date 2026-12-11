"""Persistent spawned parse children: amortize boot, keep isolation.

Each worker is a long-lived spawned interpreter running
``worker.serve_loop``: it receives ``ParseRequest``s over its pipe one
at a time and answers each with heartbeats + a final Reply, exactly
like the one-shot executor child — but the interpreter (and the
libclang shared object it loads on its first request) survives across
requests.

Isolation invariants are unchanged (parsing/worker.py):

* one request in flight per child — a child never starts the next
  request until the current Reply is sent, so no interleaving

Data flow through the pool:

  caller.lease() -> pop a ready worker from the condition variable
  -> worker.lease() marks it busy
  -> caller sends ParseRequest over the worker's pipe
  -> worker.serve_loop() receives, parses, sends Reply back
  -> caller receives Reply, calls worker.release()
  -> worker goes back to ready list, condition variable notifies

Concurrency model:

  * ParseWorkerPool is thread-safe: multiple caller threads can
    lease/release concurrently under the condition variable lock.
  * Each worker serves exactly one request at a time — the pipe is
    serialized per worker, so concurrent caller threads never share
    one child's pipe.
  * Idle watchdog: a silent child dies at parse_idle_timeout_s of no
      heartbeats, regardless of which runner owns it. This prevents
      leaked children from holding libclang resources forever.

Why the pool is shared across packages in a wave: booting a libclang
child (~1s) is the dominant cost. Sharing one pool across all files
in all packages of a wave amortizes that boot — measured as a 3.2x
warm-run regression on fmt before this was introduced.

Why not reuse the pool across waves: each wave builds its own pool
(sized by config.indexer.max_workers), so waves don't compete for
children and a wave's children are cleaned up when the wave ends.
  request — nothing but the warm interpreter persists between
  requests;
* the parent never links libclang: only proto plain data crosses the
  pipe.

Failure policy: a decoded Reply — success, the child's own exception
report, or its crash self-report — means the child survived its
handling and is healthy, so it is returned to the pool. A
parent-detected hang (idle watchdog) or a dead pipe (child killed
mid-request, e.g. segfault) means the child cannot be trusted: it is
killed and dropped, and the next lease respawns lazily. ``close``
sends the EOF sentinel and reaps every child.
"""

import multiprocessing
import threading

from ai_librarian.parsing.executor import (
    DEFAULT_IDLE_TIMEOUT_S,
    WatchState,
    terminate_and_reap,
    watch_for_reply,
)
from ai_librarian.parsing.proto import (
    REASON_CRASH,
    failure,
)


def _child_main(conn):
  """Spawned-child entry for the persistent loop (never returns)."""
  from ai_librarian.parsing.worker import serve_loop
  serve_loop(conn)


class _PoolWorker:
  """One persistent child plus the lease guard around it.

  At most one request runs per child at any time: the lease is taken
  by ``ParseWorkerPool.run`` before the send and released in its
  ``finally``, so concurrent callers never share a pipe mid-request.
  """

  def __init__(self, idle_timeout_s, spawner):
    """Create a worker backed by a spawned child.

    Args:
      idle_timeout_s: per-request idle watchdog in seconds.
      spawner: optional ``(request, conn) -> process`` callable for tests.
    """
    self._idle_timeout_s = idle_timeout_s
    self._spawner = spawner
    self._process = None
    self._conn = None
    self._leased = threading.Lock()

  def lease(self):
    """Reserve the child for the caller; ``False`` when already leased."""
    return self._leased.acquire(blocking=False)

  def release(self):
    """Give the child back to the pool."""
    self._leased.release()

  def run(self, request):
    """Serve one request; returns the child's Reply (any reason)."""
    try:
      self._ensure()
      try:
        self._conn.send(request)
      except (OSError, ValueError) as exc:
        return failure(REASON_CRASH, f"child pipe broke on send: {exc}")
      state = WatchState()
      reply, watch_failure = watch_for_reply(self._process, self._conn,
                                             self._idle_timeout_s, state)
      if watch_failure is not None:
        # Hang or dead pipe: the child's state is unknown — kill it.
        self.kill()
        return watch_failure
      # The child answered (even about its own crash/exception): the
      # interpreter is healthy and returns to the pool.
      return reply
    finally:
      self.release()

  def kill(self):
    """Terminate and drop the child; the next lease respawns it."""
    if self._process is not None:
      terminate_and_reap(self._process)
      self._process = None
    self._close_pipe()

  def close(self):
    """Ask the child to exit (EOF sentinel) and reap it."""
    if self._conn is not None:
      try:
        self._conn.send(None)
      except Exception:  # noqa: BLE001 — closing must never raise
        pass
      if self._process is not None and self._process.is_alive():
        self._process.join(5)
      self.kill()

  def _ensure(self):
    """Respawn the child when it is gone (first lease, or after a kill)."""
    if self._process is not None and self._process.is_alive():
      return
    self._close_pipe()
    parent_conn, child_conn = multiprocessing.Pipe(duplex=True)
    if self._spawner is not None:
      self._process = self._spawner(None, child_conn)
    else:
      ctx = multiprocessing.get_context("spawn")
      self._process = ctx.Process(target=_child_main, args=(child_conn,))
      self._process.start()
    self._conn = parent_conn

  def _close_pipe(self):
    """Close the pipe to the child, if open. Never raises."""
    if self._conn is not None:
      try:
        self._conn.close()
      except Exception:  # noqa: BLE001 — cleanup must never raise
        pass
      self._conn = None


class ParseWorkerPool:
  """M persistent spawned parse children behind a lease protocol.

  Args:
    size: number of children (positive). Each serves one request at a
      time; concurrent callers lease a free one or wait for a lease.
    idle_timeout_s: per-request idle watchdog, identical semantics to
      the one-shot executor (silence — not total runtime — kills).
    spawner: optional ``(request, conn) -> process-like`` callable for
      tests, mirroring ``ParseExecutor``'s seam.
  """

  def __init__(self, size=2, idle_timeout_s=DEFAULT_IDLE_TIMEOUT_S, spawner=None):
    self._size = max(1, int(size))
    self._idle_timeout_s = float(idle_timeout_s)
    self._closed = False
    self._workers = [
        _PoolWorker(self._idle_timeout_s, spawner) for _ in range(self._size)
    ]
    #: FIFO hand-off so the next caller leases the worker released
    #: longest ago (fresh respawned children drain to the back).
    self._ready = [worker for worker in self._workers]
    self._cond = threading.Condition()

  @property
  def size(self):
    return self._size

  @property
  def idle_timeout_s(self):
    return self._idle_timeout_s

  def run(self, request):
    """Serve one ParseRequest on a free (or newly spawned) child.

    Thread-safe: concurrent callers run on distinct children, or block
    until one is released. Raises ``RuntimeError`` after ``close``.
    """
    worker = self._acquire()
    try:
      return worker.run(request)
    finally:
      with self._cond:
        self._ready.append(worker)
        self._cond.notify()

  def close(self):
    """Shut every child down (idempotent). Pending callers raise."""
    with self._cond:
      self._closed = True
      self._cond.notify_all()
    for worker in self._workers:
      worker.close()

  def __enter__(self):
    return self

  def __exit__(self, *_exc):
    self.close()
    return False

  def _acquire(self):
    with self._cond:
      while True:
        if self._closed:
          raise RuntimeError("The parse worker pool is closed")
        while self._ready:
          worker = self._ready.pop(0)
          if worker.lease():
            return worker
        self._cond.wait()
