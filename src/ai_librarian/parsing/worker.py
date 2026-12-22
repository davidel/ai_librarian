"""Isolation worker: one request = one package = one spawned child.

The child side of the parsing/proto.py contract. A fresh interpreter
(spawn start method) imports this module and runs ``serve``: it builds
its own ``ClangBackend``/``ClangSession`` — dependency-injected objects
are constructed here, never received over the wire (they are
unpicklable by design, and the boundary enforces the c58512a rule) —
parses and walks the package closure, and sends back a Reply of plain
data. The ``backend`` discriminator routes ``"slang"`` requests to
``parsing/sv/sv_session.py`` (pyslang, imported only in that branch),
``"java"`` to ``parsing/java/java_session.py`` (JDK extractor child),
``"go"`` to ``parsing/go/go_session.py`` (go/types extractor child) —
each imported only in its branch; everything else takes the clang
path unchanged.

``serve_loop`` is the persistent-pool variant (parsing/pool.py): the
same ``serve`` one request at a time, for as long as the pipe stays
open. The interpreter (and the libclang shared object it loaded on its
first request) survives across requests; the session does not — each
request builds a fresh one, so nothing request-scoped leaks.

Import hygiene is load-bearing under spawn: this module is re-imported
by every fresh child, so its module-level imports stay small and
side-effect-free, and libclang loads lazily inside the backend builder
(the parent never imports it). The module-hygiene tripwire pins both
properties.
"""

import pickle
import sys

from ai_librarian.parsing.cpp.clang_session import ClangSession
from ai_librarian.parsing.proto import (
    REASON_EXCEPTION,
    ParseRequest,
    failure,
    success,
)


def serve(request, conn=None):
  """Handle one ParseRequest; never raises, returns a Reply.

  With ``conn`` set (executor mode) progress heartbeats —
  ``("hb", tus_done, batch_files)`` — stream to the parent on the same
  pipe the final reply arrives on, so the parent can watch liveness
  without a second channel. Any exception becomes a
  ``failure("exception", traceback)``: the parent only ever decodes a
  Reply, and a mid-pickle process death (segfault) arrives as evidence,
  not data.
  """
  try:
    outcome = _run(request, conn)
    reply = success(outcome)
  except Exception as exc:  # reply contract: errors ARE the payload
    import traceback
    reply = failure(
        REASON_EXCEPTION,
        "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
  if conn is not None:
    conn.send(reply)
  return reply


def _run(request, conn):
  """Dispatch one ParseRequest to its backend branch (clang/slang/java)."""
  if not isinstance(request, ParseRequest):
    raise TypeError(f"ParseRequest expected, got {type(request).__name__}")
  backend = getattr(request, "backend", None) or "clang"
  if backend == "slang":
    return _run_slang(request, conn)
  if backend == "java":
    return _run_java(request, conn)
  if backend == "go":
    return _run_go(request, conn)
  return _run_clang(request, conn)


def _run_clang(request, conn):
  """libclang branch: parse per translation unit with flag groups."""
  session = ClangSession(backend=_build_backend())

  def heartbeat(tus_done, batch_files):
    """Forward a progress heartbeat to the parent over the pipe."""
    if conn is not None:
      conn.send(("hb", tus_done, list(batch_files)))

  return session.parse_package(
      request.package_root,
      files=request.files,
      texts_by_rel=request.texts_by_rel,
      cache_dir=request.cache_dir,
      progress=heartbeat,
      flag_groups=request.flag_groups,
      flags_schema=request.flags_schema,
      include_dirs=request.include_dirs,
  )


def _run_slang(request, conn):
  """Slang session branch: pyslang is imported only here, in the child."""
  from ai_librarian.parsing.sv.sv_session import run_slang_session

  def heartbeat(done, batch_files):
    """Forward a progress heartbeat to the parent over the pipe."""
    if conn is not None:
      conn.send(("hb", done, list(batch_files)))

  return run_slang_session(
      request.package_root,
      files=request.files,
      defines=request.defines,
      include_dirs=request.sv_include_dirs,
      heartbeat=heartbeat,
  )


def _run_java(request, conn):
  """Java branch: spawn the JDK extractor as a grandchild subprocess.

  The parse child (a fresh Python interpreter) itself spawns ``java``
  to run the Compiler-Tree-API extractor; the parent process still
  never touches Java. Files are passed as argv paths (the extractor
  reads them from disk itself — no texts on the wire), NDJSON records
  come back on stdout, and javac diagnostics are drained on stderr so
  they never pollute the record stream.
  """
  from ai_librarian.parsing.java.java_session import run_java_session

  def heartbeat(done, batch_files):
    """Forward a progress heartbeat to the parent over the pipe."""
    if conn is not None:
      conn.send(("hb", done, list(batch_files)))

  return run_java_session(
      request.package_root,
      files=request.files,
      heartbeat=heartbeat,
  )


def _run_go(request, conn):
  """Go session branch: the go/types extractor is spawned only here,
  in the child (the parent never needs a Go toolchain)."""
  from ai_librarian.parsing.go.go_session import run_go_session

  def heartbeat(done, batch_files):
    """Forward a progress heartbeat to the parent over the pipe."""
    if conn is not None:
      conn.send(("hb", done, list(batch_files)))

  return run_go_session(
      request.package_root,
      files=request.files,
      heartbeat=heartbeat,
  )


def serve_loop(conn):
  """Serve ParseRequests until the pipe closes (persistent pool).

  The loop never exits on request failure: a decoded Reply means the
  interpreter is healthy, so the pool keeps the child. The parent's
  EOF sentinel (``None``) or a broken pipe ends the loop; from there
  the process exits cleanly.
  """
  while True:
    try:
      request = conn.recv()
    except (EOFError, OSError, KeyboardInterrupt):
      return
    if request is None:  # EOF sentinel from ParseWorkerPool.close
      return
    # serve() streams heartbeats and the final Reply on the same pipe;
    # the Reply is the completion marker — nothing else is sent.
    serve(request, conn)


def _build_backend():
  """Fresh ClangBackend for the child (lazy import keeps C++ deps out
  of parent-side imports)."""
  from ai_librarian.parsing.cpp.clang_ng_backend import ClangBackend
  return ClangBackend()


def main(argv):
  """Debug entry: run one request standalone, print a summary.

  Usage: ``python -m ai_librarian.parsing.worker request.pickle``
  Attach gdb / enable faulthandler here — no pipeline code paths
  involved, and the process is exactly what the executor would spawn.
  """
  with open(argv[0], "rb") as handle:
    request = pickle.load(handle)
  reply = serve(request)
  if reply.failure is not None:
    print(f"FAILED [{reply.failure.reason}]: {reply.failure.detail}", file=sys.stderr)
    return 1
  outcome = reply.outcome
  print(f"symbols={len(outcome.symbols)} events={len(outcome.resolve_events)} "
        f"tus={outcome.tus_parsed} files={outcome.files_covered} "
        f"time={outcome.parse_time_s:.1f}s")
  return 0


if __name__ == "__main__":
  raise SystemExit(main(sys.argv[1:]))
