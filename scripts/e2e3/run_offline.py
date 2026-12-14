#!/usr/bin/env python3
"""e2e3 runner: offline parse+graph verification against ground truth.

Runs the real IndexPipeline with the offline stub gateway (no LLM, no
network — socket-spy-enforced) over a cached fixture repo, exports a
normalized snapshot, and scores it against the curated YAML ground
truth. Exit code 0 iff every assertion passes.
"""

import argparse
import hashlib
import json
import os
import shutil
import socket
import sys
import time

import yaml

sys.path.insert(0, "src")

from offline_common import offline_gateway, store_snapshot

from ai_librarian.indexer.pipeline import IndexPipeline
from ai_librarian.llm.transport import FakeLLM
from ai_librarian.models import PackageRecord
from ai_librarian.parsing.cpp.clang_session import ClangSession
from ai_librarian.parsing.pool import ParseWorkerPool
from ai_librarian.storage.sqlite_store import SQLiteIndexStore

CACHE = ".chatty/scratch/e2e3/repos"
EXPORTS = ".chatty/scratch/e2e3/exports"
GT_DIR = "scripts/e2e3/ground_truth"
BUILD = ".chatty/scratch/e2e3/build"
# Hand-curated fixtures tracked IN THE REPO (no fetch step): the
# runner scores them from here whenever the cache has no copy. A
# fixture dir carries its own `sha` under this root (drift-checked
# against the GT by _verify_local_fixture_sha below).
FIXTURES = "scripts/e2e3/fixtures"

# Provider fixtures for `deps`: same pinned SHAs as fetch_fixtures.py
# (the pin itself is verified there). urllib3 is a CURATED requests-
# consumer surface: contrib/ + http2/ are optional extras whose imports
# (js, pyodide.ffi, OpenSSL, cryptography, h2) have no offline source;
# the pruning is materialized under BUILD, the fixture cache stays
# pristine.
PROVIDERS = {
    "greenlet": {
        "workspace": ".",
        "language": "python",
        "prune": ["benchmarks", "docs", "tests"],
    },
    "urllib3": {
        "workspace": "src/urllib3",
        "language": "python",
        "prune": ["contrib", "http2"],
    },
    "certifi": {
        "workspace": ".",
        "language": "python",
    },
    "idna": {
        "workspace": ".",
        "language": "python",
    },
    # httpx chain providers. httpcore: flat layout (httpcore/) and
    # depends on h11/certifi (unconditional) + anyio (import-guarded);
    # _async/http2.py + _sync/http2.py import the optional h2 extra,
    # _async/socks_proxy.py + _sync/socks_proxy.py the optional
    # socksio extra, and _backends/trio.py the optional trio backend —
    # all optional-extras files with no offline source, pruned like
    # urllib3's contrib/.
    # anyio: src-layout (src/anyio); the gate only sees TOP-LEVEL
    # imports. Most unlisted roots (sniffio/typing_extensions/
    # exceptiongroup) are imported from guarded or function scopes —
    # but _backends/_trio.py is an unconditional `import outcome` +
    # `trio.*` file and pytest_plugin.py imports the pytest
    # integration surface — both pruned (optional extras with no
    # offline source). h11: flat layout (h11/),
    # stdlib-only imports. httpx consumes the chain; _main.py is the
    # CLI (click + rich + pygments), pruned like urllib3's extras —
    # the library itself imports only stdlib + the chain.
    # `prune` entries are BASENAMES (shutil.ignore_patterns matches
    # names, not paths) — unique enough that no other file in the
    # workspace collides.
    "httpcore": {
        "workspace": "httpcore",
        "language": "python",
        "prune": ["http2.py", "socks_proxy.py", "trio.py"],
    },
    "anyio": {
        "workspace": "src/anyio",
        "language": "python",
        "prune": ["_trio.py", "pytest_plugin.py"],
    },
    "h11": {
        "workspace": "h11",
        "language": "python",
    },
    # httpx consumes the chain; _main.py is the CLI (click + rich +
    # pygments), pruned like urllib3's extras — the library itself
    # imports only stdlib + the chain.
    "httpx": {
        "workspace": "httpx",
        "language": "python",
        "prune": ["_main.py"],
    },
    # Fixture 2: pydantic (both the v2 implementation and the v1 compat
    # shim tree, no deps) is a PRIMARY fixture — its `prune` lives in
    # the YAML, not here; the pin is verified in fetch_fixtures.py.
}


def _materialize(dep):
  """Materialize a provider's workspace under BUILD (pruned copy).

  The fixture cache is pristine; pruning is applied only to the copy
  the pipeline walks. Returns the absolute workspace path.
  """
  spec = PROVIDERS[dep]
  src = os.path.join(CACHE, dep, spec["workspace"])
  if not spec.get("prune"):
    return src  # unpruned providers index straight from the cache
  dest = os.path.join(BUILD, dep)
  shutil.rmtree(dest, ignore_errors=True)
  shutil.copytree(src, dest, ignore=shutil.ignore_patterns(*spec["prune"]))
  return dest


def _source_files(ws):
  """Every file whose extension binds a registered adapter."""
  from ai_librarian.parsing.base import get_adapter

  out = set()
  for dirpath, dirnames, filenames in os.walk(ws):
    dirnames[:] = [d for d in dirnames if d != ".git"]
    for name in sorted(filenames):
      if get_adapter(name) is not None:
        out.add(os.path.relpath(os.path.join(dirpath, name), ws))
  return out


def _dep_workspaces(gt):
  """Materialized workspaces for the ground truth's `deps` list."""
  return [(dep, _materialize(dep)) for dep in gt.get("deps", [])]


def _fixture_root(gt):
  """The fixture's source root: the tracked in-repo fixture (drift-
  checked, authoritative) when one exists, else the fetched cache copy
  — a fresh clone can run without the fetch step."""
  tracked = os.path.join(FIXTURES, gt["name"])
  if os.path.isdir(tracked):
    _verify_local_fixture_sha(gt, tracked)
    return tracked
  cached = os.path.join(CACHE, gt["name"])
  if os.path.isdir(cached):
    return cached
  raise SystemExit(f"Fixture {gt['name']}: no tracked fixture under "
                   f"{tracked} and nothing cached under {CACHE} (run "
                   f"scripts/e2e3/fetch_fixtures.py)")


def _fixture_content_sha(root):
  """Deterministic 40-hex content hash of a tracked fixture dir."""
  parts = []
  for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = [d for d in dirnames if d != ".git"]
    for name in sorted(filenames):
      full = os.path.join(dirpath, name)
      rel = os.path.relpath(full, root).replace(os.sep, "/")
      with open(full, "rb") as handle:
        parts.append(f"{rel}|{hashlib.sha256(handle.read()).hexdigest()}")
  # 40 hex, the GT schema's sha width (git-SHA convention).
  return hashlib.sha256("\n".join(sorted(parts)).encode("utf-8")).hexdigest()[:40]


def _verify_local_fixture_sha(gt, tracked_root):
  """A tracked fixture is drift-checked against its GT sha pin."""
  actual = _fixture_content_sha(tracked_root)
  if actual != gt["sha"]:
    raise SystemExit(f"Tracked fixture {gt['name']} content drift: "
                     f"{actual} != {gt['sha']}")


def _fixture_workspace(gt):
  """Workspace for the fixture itself: a pruned BUILD copy when the
  YAML specifies `prune`, else the pristine source directory."""
  spec = gt.get("prune")
  root = _fixture_root(gt)
  if not spec:
    return os.path.join(root, gt["workspace"])
  dest = os.path.join(BUILD, gt["name"])
  shutil.rmtree(dest, ignore_errors=True)
  os.makedirs(os.path.dirname(dest), exist_ok=True)
  shutil.copytree(os.path.join(root, gt["workspace"]),
                  dest,
                  ignore=shutil.ignore_patterns(*spec))
  return dest


def _score(gt, stats, snap):
  checks = []

  def ck(ok, label, detail=""):
    checks.append((ok, label, detail))

  present = _source_files(os.path.join(_fixture_root(gt), gt["workspace"]))
  # Dep providers are walked from their materialized workspaces: their
  # files share the package namespace the consumer's imports resolve
  # against.
  for _, dep_ws in _dep_workspaces(gt):
    present |= _source_files(dep_ws)
  for f in gt["expected_files_present"]:
    ck(f in present, "walk " + f)
  # --- parse health from the pipeline's own stats ---
  # parse_exceptions: actual crashes — never allowlisted, always fail.
  exceptions = stats.get("parse_exceptions", {})
  zero_symbols = stats.get("zero_symbol_files", {})
  threshold = gt.get("parse_error_threshold", 0)
  ck(not exceptions, "parse_exceptions", f"{exceptions}")
  ck(len(zero_symbols) <= threshold, "zero_symbol_files", f"{zero_symbols}")
  allowed = set(gt.get("allowed_zero_symbols", []))
  unexpected = sorted(set(zero_symbols) - allowed)
  ck(not unexpected, "zero_symbol_files_explained", f"{unexpected[:6]}")

  # --- headline symbols ---
  ids = {s["symbol_id"] for s in snap["symbols"]}
  for sym in gt["headline_symbols"]:
    ck(sym in ids, "headline " + sym)
  return checks


def _score_more(gt, stats, snap, checks):
  im = stats["import_mapping"]
  for key, want in gt.get("import_verdicts", {}).items():
    got = im.get(key, [None])[0]
    ck = checks
    got_label = "verdict " + key
    detail = f"got {got!r} want {want!r}"
    ck.append((got == want, got_label, detail))
  us = stats["usage_surface"]
  for root, want in gt.get("usage_surface", {}).items():
    got = sorted(us.get(root, {}).get("apis", []))
    if isinstance(want, dict):
      # `apis` may be a subset (sample) of the real surface; call_sites
      # and symbols are asserted exactly.
      got_want = want.get("apis")
      ok_apis = got_want is not None and set(got_want) <= set(got)
      checks.append((ok_apis, "usage " + root, f"got {got}"))
      want_sites = want.get("call_sites")
      got_sites = us.get(root, {}).get("call_sites", 0)
      checks.append(
          (want_sites is None or
           got_sites == want_sites, "usage_call_sites " + root, f"got {got_sites}"))
      want_syms = want.get("symbols")
      got_syms = set(us.get(root, {}).get("symbols", []))
      checks.append((want_syms is None or set(want_syms) <= got_syms,
                     "usage_symbols " + root, f"missing {set(want_syms) - got_syms}"))
    else:
      checks.append((got == sorted(want), "usage " + root, f"got {got}"))
  edge_set = {(a, b) for a, b in snap["edges"]}
  for a, b in gt["anchor_edges"]:
    checks.append(((a, b) in edge_set, "edge " + a, ""))
  ck_syms = snap["counts"]["symbols"] >= gt["store"]["symbols_min"]
  checks.append((ck_syms, "symbols_min", f"{snap['counts']['symbols']}"))
  ck_edges = snap["counts"]["edges"] >= gt["store"]["edges_min"]
  checks.append((ck_edges, "edges_min", f"{snap['counts']['edges']}"))
  deferred = stats.get("deferred_symbols", 1)
  checks.append((deferred == 0, "deferred_zero", f"{deferred}"))
  wc = stats.get("websearch_calls", 1)
  checks.append((wc == 0, "websearch_calls_zero", f"{wc}"))


def _index_package(store, name, workspace, language, connects, pool=None):
  """Run the pipeline for one package, spying socket connects.

  Returns (stats, elapsed). The deps-first invariant requires providers
  to land in the SAME store before their consumers, so indexes stay
  sequential even in pool mode (the pool amortizes child boot).
  """
  orig = socket.socket.connect

  def spy(self, address):
    connects.append(str(address))
    return orig(self, address)

  socket.socket.connect = spy
  try:
    package = PackageRecord(package_id="local:" + name,
                            name=name,
                            version="v1",
                            language=language,
                            origin_type="local",
                            root_folder_name=name)
    pipeline = IndexPipeline(store=store,
                             gateway=offline_gateway(),
                             package=package,
                             workspace=workspace,
                             source_lookup_paths=[CACHE],
                             websearch_config=None,
                             clang_session=ClangSession(),
                             parse_pool=pool,
                             compile_commands=os.environ.get("INDEXER_COMPILE_COMMANDS",
                                                             "auto"))
    t0 = time.time()
    stats = pipeline.run()
    elapsed = time.time() - t0
  finally:
    socket.socket.connect = orig
  return stats, elapsed


def _run_pipeline(gt, db_path):
  store = SQLiteIndexStore(db_path, embedding_dimension=FakeLLM.FAKE_DIM)
  connects = []
  # The parse pool is always on: even at size 1 it amortizes the
  # spawned child's boot across the run's indexes AND across per-file
  # rescues (a one-shot spawn per rescue re-pays ~1s of boot each time
  # — measured as a 3.2x warm regression on fmt before this). The
  # indexes themselves stay sequential — the deps-first invariant
  # requires providers to land in the SAME store before their
  # consumers; waves only apply to auto-index, not this rig.
  pool_size = int(os.environ.get("INDEXER_PARSE_POOL_SIZE", "1"))
  pool = ParseWorkerPool(size=pool_size,
                         idle_timeout_s=float(
                             os.environ.get("INDEXER_PARSE_IDLE_TIMEOUT_S", "120")))
  try:
    # Providers first (deps-first invariant): a dep's sources live
    # under the shared CACHE (or a pruned BUILD copy), so the
    # consumer's externals resolve to resolvable-EXTERNAL verdicts
    # instead of failing the gate.
    for dep in gt.get("deps", []):
      spec = PROVIDERS[dep]
      dep_ws = _materialize(dep)
      _, _ = _index_package(store, dep, dep_ws, spec["language"], connects, pool)
    ws = _fixture_workspace(gt)
    stats, elapsed = _index_package(store, gt["name"], ws, gt["language"], connects,
                                    pool)
  finally:
    if pool is not None:
      pool.close()
    store.close()
  return stats, elapsed, connects


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--fixture", required=True)
  parser.add_argument("--workdir", default=".chatty/scratch/e2e3")
  parser.add_argument("--fresh",
                      action="store_true",
                      help="delete the db before running")
  parser.add_argument("--estimate",
                      action="store_true",
                      help="also run the offline LLM-call estimator over the "
                      "same workspace and append results to the report")
  args = parser.parse_args()

  with open(os.path.join(GT_DIR, args.fixture + ".yaml")) as fh:
    gt = yaml.safe_load(fh)
  gt["name"] = args.fixture

  db_path = os.path.join(args.workdir, "build", args.fixture + ".db")
  if args.fresh and os.path.exists(db_path):
    os.remove(db_path)
  os.makedirs(os.path.join(args.workdir, "build"), exist_ok=True)
  os.makedirs(EXPORTS, exist_ok=True)

  stats, elapsed, connects = _run_pipeline(gt, db_path)
  snap = store_snapshot(db_path)

  estimate = None
  if args.estimate:
    estimate = {
        "max_chat_calls": stats.get("llm_calls", 0),
        "symbol_count": stats.get("symbols", 0),
        "deferred": stats.get("deferred_symbols", 0),
    }
    print(f"[{args.fixture}] estimate: max_chat_calls={estimate['max_chat_calls']} "
          f"symbols={estimate['symbol_count']} "
          f"deferred={estimate['deferred']}")

  report = {
      "fixture": args.fixture,
      "sha": gt["sha"],
      "elapsed_s": round(elapsed, 1),
      "stats": {
          k: stats[k] for k in sorted(stats)
      },
      "socket_connects": connects,
  }
  if estimate is not None:
    report["estimate"] = estimate
  with open(os.path.join(EXPORTS, "run_" + args.fixture + ".json"), "w") as fh:
    json.dump(report, fh, indent=2, sort_keys=True)
  with open(os.path.join(EXPORTS, "snapshot_" + args.fixture + ".json"), "w") as fh:
    json.dump(snap, fh, indent=2, sort_keys=True)

  checks = _score(gt, stats, snap)
  _score_more(gt, stats, snap, checks)
  failures = [c for c in checks if not c[0]]
  for ok, label, detail in checks:
    if not ok:
      print("FAIL", label, detail)
  print(f"[{args.fixture}] {len(checks) - len(failures)}/{len(checks)} "
        f"checks pass | {elapsed:.1f}s | connects={len(connects)}")
  return 1 if failures else 0


if __name__ == "__main__":
  sys.exit(main())
