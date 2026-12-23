"""Go parse session: run the Go type-checker extractor over one batch.

The child side of the Go wiring: spawns the compiled ``GoExtractor``
binary over one whole-module semantic pass, feeds absolute file paths
on argv (the extractor reads sources from disk itself — no texts on
the wire), parses the NDJSON record stream on stdout, and drains
``go list``/type-checker diagnostics on stderr so they never pollute
the record stream.

Records (one JSON object per line, ``"t"`` discriminator):
  package — owning import path per file
  import  — one raw import path per import spec
  symbol  — kind/name/sig/doc/line-range/path
  edge    — resolved callee (``<import-path>::<Name>``) per caller
  file    — one per accepted argv file: {path, reason, diags}. Reasons:
            ``checked`` (records above), ``build-tag-excluded`` (the
            toolchain's own selection excludes it), ``symbol-free``
            (checked, declares nothing the vocabulary models), or
            ``selection-unknown`` (best-effort coverage). Membership is
            child-stated: no record means the child never saw the file.
  done    — {packages, files, diags} sentinel (always emitted; its
            absence means the child died — a hard reply failure,
            enforced here)

Record payloads land in ``ParseOutcome`` as plain data exactly as
``java_session`` does; the adapter reshapes them into
``ExtractedSymbol``/``CallEdge`` records per file.
"""

import json
import os
import subprocess
import time

from ai_librarian.parsing.proto import FileStatus, ParseOutcome

_BACKEND_LABEL = "go-types"

#: Directory the compiled extractor binary lands in (built lazily on
#: first use; gitignored).
_BIN_DIR = os.path.join(os.path.dirname(__file__), "_bin")

#: Source file the binary is compiled from.
_EXTRACTOR_SRC = os.path.join(os.path.dirname(__file__), "GoExtractor.go")

#: Compiled extractor binary name.
_EXTRACTOR_BIN = os.path.join(_BIN_DIR, "GoExtractor")

#: Binary builds are stamped by the source's mtime, like the Java
#: class cache.
_RUN_TIMEOUT_S = 600


def _go_bin(name="go"):
  """Resolve a Go toolchain binary path, honoring GOROOT when set."""
  root = os.environ.get("GOROOT")
  if root:
    candidate = os.path.join(root, "bin", name)
    if os.path.exists(candidate):
      return candidate
  return name


def _build_binary():
  """Compile GoExtractor.go into _bin/ once (idempotent, mtime-stamped).

  Raises:
    RuntimeError: ``go build`` failed — the stderr tail is included so
      the worker's failure reply names the actual compilation error.
  """
  os.makedirs(_BIN_DIR, exist_ok=True)
  if os.path.exists(_EXTRACTOR_BIN) and os.path.getmtime(
      _EXTRACTOR_BIN) >= os.path.getmtime(_EXTRACTOR_SRC):
    return
  proc = subprocess.run(
      [_go_bin(), "build", "-o", _EXTRACTOR_BIN, _EXTRACTOR_SRC],
      capture_output=True,
      text=True,
      check=False,
      timeout=300,
  )
  if proc.returncode != 0:
    raise RuntimeError(f"Go extractor build failed: {proc.stderr[-2000:]}")


def _abs_to_rel(path, package_root):
  """Workspace-relative spelling for record paths."""
  rel = os.path.relpath(path, package_root)
  return rel.replace(os.sep, "/")


def run_go_session(package_root, files, heartbeat=None):
  """One whole-module semantic pass over ``files``.

  Args:
    package_root: Absolute existing directory (the worker's cwd).
    files: Package-root-relative paths, in walk order.
    heartbeat: Optional ``(done, batch_files)`` progress callback.

  Returns:
    ParseOutcome: plain-data outcome with ``backend="go-types"``.

  Raises:
    RuntimeError: extractor build failure or nonzero child exit (the
      NDJSON contract is "always emits done"; breaking it means the
      child died, mirroring the javac session's hard failure).
  """
  started = time.time()
  _build_binary()
  abs_files = [os.path.join(package_root, rel) for rel in files]
  proc = subprocess.run(
      [_EXTRACTOR_BIN, *abs_files],
      capture_output=True,
      text=True,
      check=False,
      timeout=_RUN_TIMEOUT_S,
      cwd=package_root,
  )
  if proc.returncode != 0:
    raise RuntimeError(f"Go extractor exited {proc.returncode}: {proc.stderr[-2000:]}")

  symbols = []
  edges_by_caller = {}
  imports_by_file = {}
  packages = {}
  file_status = {}
  seen_done = False
  diagnostics = []
  for line in proc.stdout.splitlines():
    if not line.strip():
      continue
    rec = json.loads(line)
    kind = rec.get("t")
    if kind == "symbol":
      symbols.append({
          "kind": rec["kind"],
          "name": rec["name"],
          "doc": rec.get("doc", ""),
          "sig": rec.get("sig", ""),
          "path": _abs_to_rel(rec["path"], package_root),
          "start": rec.get("line", 1),
          "end": rec.get("end", rec.get("line", 1)),
      })
    elif kind == "edge":
      edges_by_caller.setdefault(rec["caller"], []).append({
          "callee": rec["callee"],
          "call_kind": rec.get("kind", "plain"),
      })
    elif kind == "import":
      rel = _abs_to_rel(rec["path"], package_root)
      imports_by_file.setdefault(rel, []).append(rec["decl"])
    elif kind == "package":
      packages[_abs_to_rel(rec["path"], package_root)] = rec["name"]
    elif kind == "file":
      file_status[_abs_to_rel(rec["path"], package_root)] = FileStatus(
          reason=rec.get("reason", "selection-unknown"),
          diags=int(rec.get("diags", 0)),
      )
    elif kind == "done":
      seen_done = True
      break
  diagnostics.append(proc.stderr[-2000:] if proc.stderr else "")

  # done-protocol enforcement: the NDJSON contract is "always emits
  # done"; a stream that ends without it means the child died mid-emit
  # (or a protocol regression dropped records) — hard failure, never a
  # partial outcome dressed up as success.
  if not seen_done:
    raise RuntimeError("Go extractor stream ended without a done record "
                       f"(exit {proc.returncode}); records are incomplete: "
                       f"{proc.stderr[-500:] if proc.stderr else '(no stderr)'}")

  symbols_by_path = {}
  for payload in symbols:
    symbols_by_path.setdefault(payload["path"], []).append(payload)
  for payload in symbols:
    payload["calls"] = tuple(edges_by_caller.get(payload["name"], ()))

  if heartbeat is not None:
    heartbeat(len(files), files)
  return ParseOutcome(
      symbols=symbols,
      resolve_events=(),
      imports_by_file=imports_by_file,
      packages_by_file=packages,
      parse_time_s=time.time() - started,
      backend=_BACKEND_LABEL,
      tus_parsed=len(files),
      files_covered=len(symbols_by_path),
      file_status_by_path=file_status,
  )
