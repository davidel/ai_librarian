"""Java parse session: run the JDK extractor over one package's files.

The child side of the Java wiring: spawns ``java`` with the compiled
extractor classes, feeds file paths on argv (the extractor reads
sources from disk itself — no texts on the wire), parses the NDJSON
record stream on stdout, and drains javac diagnostics on stderr so
they never pollute the record stream.

Records (one JSON object per line, ``"t"`` discriminator):
  package — package declaration name + path
  symbol  — kind/name/doc/sig/path/line/end
  edge    — caller/callee/kind(call|ctor)/path/line
  import  — raw/is_static/path
  diag    — severity/line/msg/path
  done    — end of stream

Groups the records into a ``ParseOutcome`` of plain data:
symbols as ``ExtractedSymbol``-shaped dicts, edges as
``CallEdge``-shaped dicts, imports per file, and a ``backend`` tag
of ``"javac-compiler-tree"``.

Child-side only: imported exclusively by ``parsing.worker``'s java
branch, so the parent process never touches Java (isolation rule
mirrors libclang/pyslang).
"""

import json
import os
import subprocess
import time

from ai_librarian.parsing.proto import ParseOutcome

_BACKEND_LABEL = "javac-compiler-tree"

#: Directory the compiled extractor classes land in (built lazily on
#: first use; gitignored).
_CLASSES_DIR = os.path.join(os.path.dirname(__file__), "_classes")

#: Source file the classes are compiled from.
_EXTRACTOR_SRC = os.path.join(os.path.dirname(__file__), "JavaExtractor.java")

#: Builtin owners whose edges are noise (implicit super(), Object/Record
#: default ctors). Filtered in-Java before emission; kept here as the
#: wire vocabulary's single point of truth.
_BUILTIN_PREFIXES = ("java.", "javax.", "jdk.", "com.sun.", "sun.")


def _jdk_bin(name):
  """Resolve a JDK binary path, honoring JAVA_HOME when set."""
  home = os.environ.get("JAVA_HOME")
  if home:
    candidate = os.path.join(home, "bin", name)
    if os.path.exists(candidate):
      return candidate
  return name


def _build_classes():
  """Compile java_extractor.java into _classes/ once (idempotent).

  Raises:
    RuntimeError: javac failed — the stderr tail is included so the
      worker's failure reply names the actual compilation error.
  """
  os.makedirs(_CLASSES_DIR, exist_ok=True)
  stamp = os.path.join(_CLASSES_DIR, "JavaExtractor.class")
  if os.path.exists(stamp) and os.path.getmtime(stamp) >= os.path.getmtime(
      _EXTRACTOR_SRC):
    return
  result = subprocess.run(
      [_jdk_bin("javac"), "-d", _CLASSES_DIR, _EXTRACTOR_SRC],
      capture_output=True,
      text=True,
      check=False,
      timeout=120,
  )
  if result.returncode != 0:
    raise RuntimeError(f"javac failed ({result.returncode}): {result.stderr[-2000:]}")


def _abs_to_rel(path, package_root):
  """Strip the package root prefix, returning a workspace-relative path."""
  if path.startswith(package_root):
    rel = path[len(package_root):]
    return rel.lstrip(os.sep).replace(os.sep, "/")
  return path.replace(os.sep, "/")


def run_java_session(package_root, files, heartbeat=None):
  """Run the extractor over ``files``; returns a ParseOutcome.

  Args:
    package_root: Absolute package root (the extractor reads files
      from disk itself — no texts on the wire).
    files: Ordered package-relative cover list (manifest order).
    heartbeat: Optional ``(done, batch_files)`` progress callback.

  Returns:
    ParseOutcome: plain-data outcome with ``backend="javac-compiler-tree"``.
  """
  started = time.time()
  _build_classes()
  abs_files = [os.path.join(package_root, rel) for rel in files]
  argv = [_jdk_bin("java"), "-cp", _CLASSES_DIR, "JavaExtractor", *abs_files]
  proc = subprocess.run(
      argv,
      capture_output=True,
      text=True,
      check=False,
      timeout=600,
  )
  if proc.returncode != 0:
    # A nonzero exit from the extractor is a hard failure: the NDJSON
    # contract is "always emits done" — breaking it means the JVM died.
    raise RuntimeError(
        f"java extractor exited {proc.returncode}: {proc.stderr[-2000:]}")

  symbols = []
  edges_by_caller = {}
  imports_by_file = {}
  packages = {}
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
          "kind": rec.get("kind", "call"),
          "path": _abs_to_rel(rec["path"], package_root),
          "line": rec.get("line", 1),
      })
    elif kind == "import":
      imports_by_file.setdefault(_abs_to_rel(rec["path"], package_root), []).append({
          "raw": rec["raw"],
          "is_static": rec.get("is_static") == "true",
      })
    elif kind == "package":
      packages[_abs_to_rel(rec["path"], package_root)] = rec["name"]
    elif kind == "diag":
      diagnostics.append(rec)
    elif kind == "done":
      break

  # Attach each edge to its caller's symbol payload (the caller
  # qualified name is the symbol stream's identity), so the adapter
  # can shape them into CallEdges without a second pass.
  for payload in symbols:
    payload["calls"] = tuple(edges_by_caller.get(payload["name"], ()))

  if heartbeat is not None:
    heartbeat(len(files), files)
  _ = diagnostics, _BUILTIN_PREFIXES  # wired in Phase 3 adapter
  return ParseOutcome(
      symbols=symbols,
      resolve_events=(),
      imports_by_file=imports_by_file,
      packages_by_file=packages,
      parse_time_s=time.time() - started,
      backend=_BACKEND_LABEL,
      tus_parsed=len(files),
      files_covered=len(files),
  )
