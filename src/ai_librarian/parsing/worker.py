"""Isolation worker: one request = one package = one spawned child.

The child side of the parsing/proto.py contract. A fresh interpreter
(spawn start method) imports this module and runs ``serve``: it builds
its own ``ClangBackend``/``ClangSession`` — dependency-injected objects
are constructed here, never received over the wire (they are
unpicklable by design, and the boundary enforces the c58512a rule) —
parses and walks the package closure, and sends back a Reply of plain
data.

Import hygiene is load-bearing under spawn: this module is re-imported
by every fresh child, so its module-level imports stay small and
side-effect-free, and libclang loads lazily inside the backend builder
(the parent never imports it). The module-hygiene tripwire pins both
properties.
"""

import pickle
import sys

from ai_librarian.parsing.clang_session import ClangSession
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
  if not isinstance(request, ParseRequest):
    raise TypeError(f"ParseRequest expected, got {type(request).__name__}")
  session = ClangSession(backend=_build_backend())

  def heartbeat(tus_done, batch_files):
    if conn is not None:
      conn.send(("hb", tus_done, list(batch_files)))

  return session.parse_package(
      request.package_root,
      files=request.files,
      texts_by_rel=request.texts_by_rel,
      cache_dir=request.cache_dir,
      progress=heartbeat,
  )


def _build_backend():
  from ai_librarian.parsing.clang_ng_backend import ClangBackend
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
