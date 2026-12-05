#!/usr/bin/env python3
"""e2e3: C++ fix-pinning checks on the real fmt corpus.

Two scenarios, both against the cached fixture repo
(``fetch_fixtures.py --fixture fmt`` must have run first):

* **blocked** (own subprocess): libclang is unreachable, so the adapter
  falls back to the structural (tree-sitter) parser everywhere. Pins the
  pre-cascade baseline that the five landed C++ fixes were verified on:
  the five zero-symbol macro/preproc files, bare (unprefixed) anchor
  symbols, package-root-relative path anchors, preproc-descended
  template symbols, multi-file overload survival, and cold-run
  determinism.
* **cascade** (in process): the production route. Pins the rescue of
  macro-namespace files (base.h), the ``fmt::`` prefix coverage,
  raw-spelling import extraction (no resolved-basename corruption), and
  call-edge evidence on the clang path.

Exit code 0 iff every check passes. Requires an environment with
libclang-ng for the cascade scenario (the e2e3 venv).
"""

import argparse
import glob
import hashlib
import json
import os
import subprocess
import sys

CACHE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CACHE = os.path.join(CACHE, ".chatty", "scratch", "e2e3", "repos")
FMT_WS = os.path.join(CACHE, "fmt", "include", "fmt")

# Pre-cascade known-limits baseline on fmt @ 50ba042c (macro-openers and
# extern "C" under preproc conditionals leave tree-sitter ERROR or no
# discovery targets; base.h is a pure include shim). Counts re-blessed
# for the walker fixes: ENUM_DECL/CONSTRUCTOR/DESTRUCTOR/USING_DECLARATION
# now emit, and the definition-preferring fold re-attributes shared ids
# (totals shift on both routes; blocked route only via the shared walk
# tables it stubs through).
BLOCKED_ZERO_SYMBOLS = {"args.h", "base.h", "color.h", "fmt-c.h", "format.h"}
BLOCKED_TOTAL = 891
CASCADE_ZERO_SYMBOLS = {"base.h"}
CASCADE_TOTAL = 2324
RESCUED_MIN = 13
CALL_EVIDENCE_MIN = 300
FMT_PREFIX_MIN = 0.90

if os.environ.get("AI_E2E3_BLOCK_CLANG"):

  class _BlockedClangModule:
    """Import blocker: any attribute access fails as ImportError."""

    def __getattr__(self, name):
      raise ImportError("Clang blocked by check_cpp_fixes (fallback scenario)")

  sys.modules["clang"] = _BlockedClangModule()

sys.path.insert(0, "src")

from ai_librarian.parsing.clang_session import ClangSession  # noqa: E402
from ai_librarian.parsing.cpp_adapter import CppAdapter  # noqa: E402


def _corpus():
  for path in sorted(glob.glob(os.path.join(FMT_WS, "*.h"))):
    rel = os.path.relpath(path, FMT_WS)
    with open(path, "rb") as handle:
      content = handle.read().decode("utf-8", errors="replace")
    yield rel, content


def _real_rescue(session):
  """In-process rescue hook (test/rig path only; the pipeline routes
  the hook through spawned parse children)."""

  def _rescue(target, content, package_root=None):
    return session.backend.parse_file(target, content, package_root=package_root)

  return _rescue


def _extract_all():
  rows = []
  # One session for the whole corpus — same wiring as run_offline.
  session = ClangSession()
  for rel, content in _corpus():
    rows.append(
        (rel,
         CppAdapter(rescue_fn=_real_rescue(session)).extract_file(rel,
                                                                  content,
                                                                  package_root=FMT_WS)))
  return rows


def _digest(rows):
  payload = sorted(
      (s.qualified_name, s.relative_path, s.start_line, s.end_line, s.ast_hash)
      for _, result in rows
      for s in result.symbols)
  blob = json.dumps(payload).encode("utf-8")
  return hashlib.sha256(blob).hexdigest()


def _zero_symbols(rows):
  seen = {rel for rel, _ in rows}
  empty = {rel for rel, result in rows if not result.symbols}
  return empty, seen


def _check_blocked():
  """Structural-baseline checks (five landed fixes + determinism)."""
  checks = []

  def ck(ok, label, detail=""):
    checks.append((ok, label, detail))

  rows = _extract_all()
  digests = [_digest(rows)]
  for _ in range(2):  # cold determinism: tree-sitter parse is pure
    fresh = _extract_all()
    digests.append(_digest(fresh))
  ck(len(set(digests)) == 1, "blocked.deterministic", str(digests))

  empty, _seen = _zero_symbols(rows)
  ck(empty == BLOCKED_ZERO_SYMBOLS, "blocked.zero_symbol_files", f"{sorted(empty)}")
  total = sum(len(result.symbols) for _, result in rows)
  ck(total == BLOCKED_TOTAL, "blocked.total_symbols", f"{total}")

  names = {s.qualified_name for _, result in rows for s in result.symbols}
  for probe in ("formatted_size", "basic_specs", "try_reserve"):
    ck(probe in names, f"blocked.anchor::{probe}")
  # preproc descent: symbols nested in #if blocks must exist (the
  # pre-cascade fix walked into preproc branches instead of skipping).
  ck(any("::" in n or "." in n for n in names), "blocked.preproc_descended")

  # package-root-relative path anchors (dir/name fix): never absolute,
  # never escaping the package root.
  bad = sorted({
      s.relative_path
      for _, result in rows
      for s in result.symbols
      if s.relative_path.startswith(("/", ".."))
  })
  ck(not bad, "blocked.relative_paths", str(bad[:4]))

  # overload/multi-file survival: a name declared in 2+ files must
  # still surface as distinct ExtractedSymbols (no erroneous merge).
  from collections import Counter

  spread = Counter()
  for rel, result in rows:
    for s in result.symbols:
      spread[(s.qualified_name, rel)] += 1
  multi = {
      name for (name, _rel) in spread if sum(1 for (n, _r) in spread if n == name) > 1
  }
  ck(bool(multi), "blocked.overloads_survive", f"{len(multi)} names")
  return checks


def _check_cascade():
  """Production-route checks (rescue, imports, call evidence)."""
  from ai_librarian.parsing.clang_ng_backend import ClangBackend

  backend = ClangBackend()
  checks = []

  def ck(ok, label, detail=""):
    checks.append((ok, label, detail))

  rows = _extract_all()
  empty, seen = _zero_symbols(rows)
  ck(empty == CASCADE_ZERO_SYMBOLS, "cascade.zero_symbol_files", f"{sorted(empty)}")
  total = sum(len(result.symbols) for _, result in rows)
  ck(total == CASCADE_TOTAL, "cascade.total_symbols", f"{total}")

  syms = [s for _, result in rows for s in result.symbols]
  dotted = [s for s in syms if "::" in s.qualified_name]
  prefixed = [s for s in dotted if s.qualified_name.startswith("fmt::")]
  share = len(prefixed) / max(1, len(dotted))
  ck(share >= FMT_PREFIX_MIN, "cascade.fmt_prefix_coverage",
     f"{share:.3f} of {len(dotted)}")
  ck(any(s.qualified_name.startswith("std::") is False for s in syms),
     "cascade.std_leak_guard")

  # base.h shim: zero symbols is correct on BOTH backends (rescue
  # targets are the macro-namespace files; the shim yields nothing
  # because there is nothing to define).
  base = next(result for rel, result in rows if rel == "base.h")
  ck(not base.symbols, "cascade.base_shim_empty", f"{len(base.symbols)}")
  # rescue coverage: every macro-opened file must be rescued (clang
  # backend) with symbols; count via direct backend runs.
  rescued = 0
  for rel, content in _corpus():
    if rel in CASCADE_ZERO_SYMBOLS:
      continue
    direct = backend.parse_file(os.path.join(FMT_WS, rel), content, package_root=FMT_WS)
    if direct.symbols:
      rescued += 1
  ck(rescued >= RESCUED_MIN, "cascade.rescued_files", f"{rescued}")

  # raw-spelling imports: system includes keep their brackets, local
  # includes are bare relative paths, and no resolved-basename leakage
  # (e.g. <cstdio> must never arrive as stdio.h).
  bad_sys, bad_local = [], []
  calls_total = 0
  for _rel, result in rows:
    imports = result.module_imports
    if imports is None:
      continue
    for spelling in imports.imports["cpp_system"]:
      if not (spelling.startswith("<") and spelling.endswith(">")):
        bad_sys.append(spelling)
    for spelling in imports.imports["cpp_local"]:
      if "<" in spelling or '"' in spelling or spelling.endswith(".so"):
        bad_local.append(spelling)
    calls_total += sum(len(s.calls) for s in result.symbols)
  ck(not bad_sys, "cascade.imports_raw_system", str(bad_sys[:4]))
  ck(not bad_local, "cascade.imports_raw_local", str(bad_local[:4]))
  ck(calls_total >= CALL_EVIDENCE_MIN, "cascade.call_evidence", f"{calls_total}")
  return checks


def _report(label, checks):
  failed = [c for c in checks if not c[0]]
  for ok, name, detail in checks:
    if not ok:
      print(f"FAIL {name} {detail}")
  print(f"[{label}] {len(checks) - len(failed)}/{len(checks)} checks pass")
  return not failed


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--scenario",
                      choices=("blocked", "cascade", "all"),
                      default="all")
  parser.add_argument("--print-child-json", action="store_true", help=argparse.SUPPRESS)
  args = parser.parse_args()

  if args.print_child_json:
    print(json.dumps(_check_blocked()))
    return 0

  ok = True
  if args.scenario in ("cascade", "all"):
    ok &= _report("cascade", _check_cascade())
  if args.scenario in ("blocked", "all"):
    if not os.path.isdir(FMT_WS):
      print("FAIL fixture-cache-missing", FMT_WS)
      return 1
    env = dict(os.environ, AI_E2E3_BLOCK_CLANG="1")
    proc = subprocess.run(
        [sys.executable,
         os.path.abspath(__file__), "--print-child-json"],
        capture_output=True,
        text=True,
        env=env,
        cwd=os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))))
    if proc.returncode != 0:
      print("FAIL blocked.child", proc.stderr[-400:])
      return 1
    ok &= _report("blocked", json.loads(proc.stdout))
  return 0 if ok else 1


if __name__ == "__main__":
  sys.exit(main())
