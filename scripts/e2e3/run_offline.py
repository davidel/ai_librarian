#!/usr/bin/env python3
"""e2e3 runner: offline parse+graph verification against ground truth.

Runs the real IndexPipeline with the offline stub gateway (no LLM, no
network — socket-spy-enforced) over a cached fixture repo, exports a
normalized snapshot, and scores it against the curated YAML ground
truth. Exit code 0 iff every assertion passes.
"""

import argparse
import json
import os
import socket
import sys
import time

import yaml

sys.path.insert(0, "src")

from offline_common import offline_gateway, store_snapshot

from ai_librarian.indexer.pipeline import IndexPipeline
from ai_librarian.llm.transport import FakeLLM
from ai_librarian.models import PackageRecord
from ai_librarian.storage.sqlite_store import SQLiteIndexStore

CACHE = ".chatty/scratch/e2e3/repos"
EXPORTS = ".chatty/scratch/e2e3/exports"
GT_DIR = "scripts/e2e3/ground_truth"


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


def _score(gt, stats, snap):
  checks = []

  def ck(ok, label, detail=""):
    checks.append((ok, label, detail))

  present = _source_files(os.path.join(CACHE, gt["name"], gt["workspace"]))
  for f in gt["expected_files_present"]:
    ck(f in present, "walk " + f)
  # --- parse health from the pipeline's own stats ---
  perrs = stats.get("parse_errors", {})
  threshold = gt.get("parse_error_threshold", 0)
  ck(len(perrs) <= threshold, "parse_errors", f"{perrs}")
  allowed = set(gt.get("allowed_zero_symbols", []))
  unexpected = sorted(set(perrs) - allowed)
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


def _run_pipeline(gt, db_path):
  store = SQLiteIndexStore(db_path, embedding_dimension=FakeLLM.FAKE_DIM)
  connects = []
  orig = socket.socket.connect

  def spy(self, address):
    connects.append(str(address))
    return orig(self, address)

  socket.socket.connect = spy
  try:
    ws = os.path.join(CACHE, gt["name"], gt["workspace"])
    package = PackageRecord(package_id="local:" + gt["name"],
                            name=gt["name"],
                            version="v1",
                            language=gt["language"],
                            origin_type="local",
                            root_folder_name=gt["name"])
    pipeline = IndexPipeline(store=store,
                             gateway=offline_gateway(),
                             package=package,
                             workspace=ws,
                             source_lookup_paths=[CACHE + "/" + gt["name"]],
                             websearch_config=None)
    t0 = time.time()
    stats = pipeline.run()
    elapsed = time.time() - t0
  finally:
    socket.socket.connect = orig
  store.close()
  return stats, elapsed, connects


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--fixture", required=True)
  parser.add_argument("--workdir", default=".chatty/scratch/e2e3")
  parser.add_argument("--fresh",
                      action="store_true",
                      help="delete the db before running")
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

  report = {
      "fixture": args.fixture,
      "sha": gt["sha"],
      "elapsed_s": round(elapsed, 1),
      "stats": {
          k: stats[k] for k in sorted(stats)
      },
      "socket_connects": connects,
  }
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
