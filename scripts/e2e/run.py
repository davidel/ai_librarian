#!/usr/bin/env python3
"""Unified e2e runner: offline and online end-to-end verification.

One fixture registry, three subcommands, two transport modes:

  fetch   — clone/verify the pinned fixture repos (shallow, cached).
  index   — run the real pipeline over a fixture.
            --mode offline: stub gateway, socket-spy-enforced no-network,
            structural ground-truth checks; --estimate reports the LLM
            call count a warm run needs (the pre-flight cost probe).
            --mode online: real CLI wiring, real gateway + websearch.
  score   — golden query-recall scoring over an ONLINE index store
            (>= 80% of queries must recall the expected symbol in top-5).

Exit code 0 iff every check passes.
"""

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

sys.path.insert(0, "src")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from offline_support import offline_gateway, store_snapshot

from ai_librarian.config.loader import load_config
from ai_librarian.indexer.pipeline import IndexPipeline
from ai_librarian.llm.transport import FakeLLM
from ai_librarian.models import PackageRecord
from ai_librarian.parsing.cpp.clang_session import ClangSession
from ai_librarian.parsing.pool import ParseWorkerPool
from ai_librarian.storage.base import open_index_store

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CACHE = os.path.join(".chatty", "scratch", "e2e", "repos")
EXPORTS = os.path.join(".chatty", "scratch", "e2e", "exports")
BUILD = os.path.join(".chatty", "scratch", "e2e", "build")
GT_DIR = os.path.join("scripts", "e2e", "ground_truth")
REGISTRY = os.path.join("scripts", "e2e", "fixtures.yaml")

DEFAULT_RPM_GATE = 0.8

with open(REGISTRY, encoding="utf-8") as _fh:
  REGISTRY_DATA = yaml.safe_load(_fh)
FETCH_SPECS = REGISTRY_DATA["fetch"]
PROVIDERS = REGISTRY_DATA["providers"]
QUERIES = REGISTRY_DATA["queries"]
QUERIES_AGENT = REGISTRY_DATA.get("queries_agent", {})
FIXTURE_SETS = REGISTRY_DATA["fixtures"]
LANG_FIXTURES = {lang: name for name, (lang, _) in FIXTURE_SETS.items()}

# --------------------------------------------------------------------------
# fetch
# --------------------------------------------------------------------------

# Optional fetch accelerator. If a superproxy instance is reachable (a
# machine-specific setup — NOT a project dependency), clones go through its
# Git Smart HTTP route and bypass GitHub's unauthenticated-clone throttling.
# When the proxy is absent or unreachable, we fall back to plain
# github.com cloning; everything must keep working without it.
SUPERPROXY_URL = os.environ.get("AI_LIBRARIAN_SUPERPROXY_URL",
                                "http://host.docker.internal:9400")
SUPERPROXY_TIMEOUT_S = 3


def _proxy_available():
  """ONE probe decides the fetch route for the whole run. Any HTTP
  response (including 404 on /) proves the proxy is up. Unset URL means
  no proxy: straight git, by definition."""
  if not SUPERPROXY_URL:
    return False
  probe = urllib.request.Request(SUPERPROXY_URL, method="HEAD")
  try:
    urllib.request.urlopen(probe, timeout=SUPERPROXY_TIMEOUT_S)
  except urllib.error.HTTPError:
    return True
  except (urllib.error.URLError, OSError):
    return False
  return True


def _proxy_clone_url(spec_url):
  """Rewrite a github.com URL to the superproxy route, or None for
  non-github URLs. Route selection itself is decided once per run by
  _proxy_available(); a mid-run proxy failure is an error, NOT a silent
  fallback to direct cloning."""
  parsed = urllib.parse.urlparse(spec_url)
  if parsed.netloc != "github.com" or not parsed.path.startswith("/"):
    return None
  repo = parsed.path.strip("/")
  if not repo.endswith(".git"):
    repo += ".git"
  return f"{SUPERPROXY_URL.rstrip('/')}/github-git/{repo}"


def _run_git(args):
  subprocess.run(args, check=True)


def _fixture_sha(name):
  """Pin for a fixture: the registry's fetch entry, else the GT yaml."""
  if name in FETCH_SPECS:
    return FETCH_SPECS[name]["sha"]
  with open(os.path.join(GT_DIR, name + ".yaml"), encoding="utf-8") as fh:
    return yaml.safe_load(fh)["sha"]


def _resolve_head(url):
  """Current default-branch HEAD sha of a remote repo (via ls-remote)."""
  out = subprocess.run(["git", "ls-remote", url, "HEAD"],
                       check=True,
                       capture_output=True,
                       text=True).stdout
  return out.split()[0]


def _clone_cmd(url, dest):
  """Shallow, no-checkout repo init."""
  return ["git", "clone", "--depth", "1", "--no-checkout", url, dest]


def _shallow_fetch_to(url, dest, pin):
  """Init a shallow repo at url and fetch exactly the pinned sha."""
  _run_git(["git", "init", "-q", dest])
  _run_git(["git", "-C", dest, "remote", "add", "origin", url])
  _run_git(["git", "-C", dest, "fetch", "--depth", "1", "origin", pin])
  _run_git(["git", "-C", dest, "checkout", "-q", "FETCH_HEAD"])


def cmd_fetch(args):
  names = args.fixtures or sorted(
      set(FETCH_SPECS) |
      {f for f in FIXTURE_SETS if f not in ("demo_repo", "demo_repo_cpp", "tiny-gpu")})
  # Route is decided ONCE for the whole run: probe the configured
  # superproxy; use it for every github.com fetch if it answers, else
  # straight github.com. There is NO per-fixture fallback between the
  # two — a failed fetch through the chosen route is a failed fetch.
  use_proxy = _proxy_available()
  route = "superproxy" if use_proxy else "direct github.com"
  print(f"fetch route: {route} ({SUPERPROXY_URL if use_proxy else 'no proxy'})")
  failed = False
  for name in names:
    if name not in FETCH_SPECS:
      print(f"{name}: no fetch spec (tracked fixture) — skipped")
      continue
    spec = FETCH_SPECS[name]
    dest = os.path.join(CACHE, name)
    # `head: true` clones the remote default-branch tip instead of the
    # pinned sha (bring-up/debug only — see fixtures.yaml header).
    at_head = spec.get("head") is True
    pin = None if at_head else spec["sha"]
    clone_url = (_proxy_clone_url(spec["url"]) if use_proxy else None) or spec["url"]
    if os.path.isdir(os.path.join(dest, ".git")):
      actual = subprocess.run(["git", "-C", dest, "rev-parse", "HEAD"],
                              capture_output=True,
                              text=True).stdout.strip()
      if at_head:
        remote_head = _resolve_head(clone_url)
        if actual == remote_head:
          print(f"{name}: cache OK at HEAD ({actual[:12]})")
          continue
        print(
            f"{name}: HEAD moved: cache {actual[:12]} != remote "
            f"{remote_head[:12]} — re-fetching",
            file=sys.stderr)
      elif actual == pin:
        print(f"{name}: cache OK ({actual[:12]})")
        continue
      else:
        print(
            f"{name}: SHA DRIFT: cache {actual[:12]} != pinned "
            f"{pin[:12]} — re-fetching",
            file=sys.stderr)
      shutil.rmtree(dest)
    os.makedirs(CACHE, exist_ok=True)
    what = "HEAD" if at_head else pin[:12]
    print(f"{name}: cloning via {route} at {what}")
    # Shallow fetch of the exact configured sha: the configs list SHAs, and
    # `git fetch --depth 1 origin <sha>` downloads just that commit (GitHub
    # serves raw-sha wants via allow-tip/reachable-sha1-in-want). A
    # full-history `git clone` downloads tens/hundreds of MB and hangs for
    # minutes under GitHub throttling — never used here. HEAD mode clones
    # the default branch tip directly.
    try:
      if at_head:
        _run_git(_clone_cmd(clone_url, dest))
      else:
        _shallow_fetch_to(clone_url, dest, pin)
    except subprocess.CalledProcessError as error:
      print(f"{name}: fetch failed: {error}", file=sys.stderr)
      failed = True
  return 1 if failed else 0


# --------------------------------------------------------------------------
# offline index + ground-truth checks
# --------------------------------------------------------------------------


def _materialize(dep):
  """Materialize a provider's workspace under BUILD (pruned copy)."""
  spec = PROVIDERS[dep]
  src = os.path.join(CACHE, dep, spec["workspace"])
  if not spec.get("prune"):
    return src
  dest = os.path.join(BUILD, dep)
  shutil.rmtree(dest, ignore_errors=True)
  os.makedirs(os.path.dirname(dest), exist_ok=True)
  shutil.copytree(src, dest, ignore=shutil.ignore_patterns(*spec["prune"]))
  return dest


def _fixture_root(gt):
  """Fixture source root: tracked in-repo copy when present, else cache."""
  tracked = os.path.join("scripts", "e2e", "fixtures", gt["name"])
  if os.path.isdir(tracked):
    return tracked
  return os.path.join(CACHE, gt["name"])


def _fixture_workspace(gt):
  """Workspace for the fixture: pruned BUILD copy when the GT yaml asks."""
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
  return [(dep, _materialize(dep)) for dep in gt.get("deps", [])]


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


def _verify_local_fixture_sha(gt):
  """Drift-check a tracked in-repo fixture against its GT sha pin."""
  tracked = os.path.join("scripts", "e2e", "fixtures", gt["name"])
  if not os.path.isdir(tracked) or not gt.get("sha"):
    return
  actual = _fixture_content_sha(tracked)
  if actual != gt["sha"]:
    raise SystemExit(f"Tracked fixture {gt['name']} content drift: "
                     f"{actual} != {gt['sha']}")


def _index_package(store, name, workspace, language, connects, pool=None):
  """Run the pipeline for one package, spying socket connects."""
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


def _run_pipeline(gt, store_uri):
  """Run the offline pipeline against the configured store URI."""
  store = open_index_store(store_uri, embedding_dimension=FakeLLM.FAKE_DIM)
  connects = []
  pool = ParseWorkerPool()
  try:
    for dep, dep_ws in _dep_workspaces(gt):
      spec = PROVIDERS[dep]
      _index_package(store, dep, dep_ws, spec["language"], connects, pool)
    ws = _fixture_workspace(gt)
    stats, elapsed = _index_package(store, gt["name"], ws, gt["language"], connects,
                                    pool)
    # Snapshot while the store is still open; closing is the caller's
    # concern no longer, so hand the snapshot back with the stats.
    snap = store_snapshot(store)
  finally:
    if pool is not None:
      pool.close()
    store.close()
  return stats, elapsed, connects, snap


def _score(gt, stats, snap, checks):
  present = _source_files(os.path.join(_fixture_root(gt), gt["workspace"]))
  for _, dep_ws in _dep_workspaces(gt):
    present |= _source_files(dep_ws)
  for f in gt["expected_files_present"]:
    checks.append((f in present, "walk " + f, ""))

  exceptions = stats.get("parse_exceptions", {})
  zero_symbols = stats.get("zero_symbol_files", {})
  threshold = gt.get("parse_error_threshold", 0)
  checks.append((not exceptions, "parse_exceptions", f"{exceptions}"))
  checks.append((len(zero_symbols)
                 <= threshold, "zero_symbol_files", f"{zero_symbols}"))
  allowed = set(gt.get("allowed_zero_symbols", []))
  unexpected = sorted(set(zero_symbols) - allowed)
  checks.append((not unexpected, "zero_symbol_files_explained", f"{unexpected[:6]}"))

  ids = {s["symbol_id"] for s in snap["symbols"]}
  for sym in gt["headline_symbols"]:
    checks.append((sym in ids, "headline " + sym, ""))

  im = stats["import_mapping"]
  for key, want in gt.get("import_verdicts", {}).items():
    got = im.get(key, [None])[0]
    checks.append((got == want, "verdict " + key, f"got {got!r} want {want!r}"))

  us = stats["usage_surface"]
  for root, want in gt.get("usage_surface", {}).items():
    got = sorted(us.get(root, {}).get("apis", []))
    if isinstance(want, dict):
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

  checks.append(
      (snap["counts"]["symbols"]
       >= gt["store"]["symbols_min"], "symbols_min", f"{snap['counts']['symbols']}"))
  checks.append(
      (snap["counts"]["edges"]
       >= gt["store"]["edges_min"], "edges_min", f"{snap['counts']['edges']}"))
  deferred = stats.get("deferred_symbols", 1)
  checks.append((deferred == 0, "deferred_zero", f"{deferred}"))
  wc = stats.get("websearch_calls", 1)
  checks.append((wc == 0, "websearch_calls_zero", f"{wc}"))


def cmd_index_offline(args):
  with open(os.path.join(GT_DIR, args.fixture + ".yaml"), encoding="utf-8") as fh:
    gt = yaml.safe_load(fh)
  gt["name"] = args.fixture
  _verify_local_fixture_sha(gt)

  config = load_config(args.config)
  store_uri = config.index_store_uri
  if args.fresh:
    # Backend-agnostic fresh start: purge packages through the public
    # API instead of deleting a SQLite file, so Postgres works too.
    fresh_store = open_index_store(store_uri, embedding_dimension=FakeLLM.FAKE_DIM)
    try:
      for rec in fresh_store.scan("package"):
        # Full purge: symbols, edges, filestamps, source files, and the
        # package's own records — one public call per package.
        fresh_store.delete_package(rec["package_id"])
    finally:
      fresh_store.close()
  os.makedirs(BUILD, exist_ok=True)
  os.makedirs(EXPORTS, exist_ok=True)

  stats, elapsed, connects, snap = _run_pipeline(gt, store_uri)

  estimate = {
      "max_chat_calls": stats.get("llm_calls", 0),
      "symbol_count": stats.get("symbols", 0),
      "deferred": stats.get("deferred_symbols", 0),
  }
  print(f"[{args.fixture}] estimate: max_chat_calls="
        f"{estimate['max_chat_calls']} symbols={estimate['symbol_count']} "
        f"deferred={estimate['deferred']}")

  report = {
      "fixture": args.fixture,
      "elapsed_s": round(elapsed, 1),
      "stats": {
          k: stats[k] for k in sorted(stats)
      },
      "socket_connects": connects,
      "estimate": estimate,
  }
  with open(os.path.join(EXPORTS, "run_" + args.fixture + ".json"), "w") as fh:
    json.dump(report, fh, indent=2, sort_keys=True)
  with open(os.path.join(EXPORTS, "snap_" + args.fixture + ".json"), "w") as fh:
    json.dump(snap, fh, indent=2, sort_keys=True)

  checks = []
  _score(gt, stats, snap, checks)
  failures = [c for c in checks if not c[0]]
  for ok, label, detail in checks:
    if not ok:
      print("FAIL", label, detail)
  print(f"[{args.fixture}] {len(checks) - len(failures)}/{len(checks)} "
        f"checks pass | {elapsed:.1f}s | connects={len(connects)}")
  return 1 if failures else 0


# --------------------------------------------------------------------------
# online index + query scoring
# --------------------------------------------------------------------------


def cmd_index_online(args):
  """Index via the real CLI. Dry-run first reports the offline estimate."""
  fixture = args.fixture
  workspace = args.workspace or _online_workspace(fixture)
  db_path = os.path.join(BUILD, fixture + ".db")
  os.makedirs(BUILD, exist_ok=True)

  cmd = [
      sys.executable, "-m", "ai_librarian.cli", "--config-file", args.config, "index",
      workspace
  ]
  env = dict(os.environ, INDEX_STORE_URI="sqlite:" + db_path)

  if not args.yes:
    print(f"[{fixture}] pre-flight estimate (offline, zero cost)...")
    estimate = _offline_estimate(fixture, workspace)
    print(f"[{fixture}] estimated chat calls for a FRESH index: "
          f"{estimate['fresh']}; warm/incremental re-index: "
          f"{estimate['warm']}")
    if estimate["warm"] > args.max_calls:
      print(
          f"[{fixture}] ABORT: warm estimate {estimate['warm']} exceeds "
          f"--max-calls {args.max_calls}. Re-indexing should be nearly "
          "free when nothing changed; a large warm estimate means a "
          "freshness problem. Use --yes to override.",
          file=sys.stderr)
      return 1
    if args.dry_run:
      print(f"[{fixture}] dry-run: would run {' '.join(cmd)}")
      return 0
  else:
    if args.dry_run:
      print(f"[{fixture}] dry-run: would run {' '.join(cmd)}")
      return 0

  t0 = time.time()
  proc = subprocess.run(cmd, env=env, cwd=ROOT)
  elapsed = time.time() - t0
  print(f"[{fixture}] index finished in {elapsed:.1f}s (exit {proc.returncode})")
  return proc.returncode


def _online_workspace(fixture):
  """Default CLI workspace: registry `online_workspace`, else fetch
  workspace, else the repo root."""
  if fixture in FETCH_SPECS and FETCH_SPECS[fixture].get("online_workspace"):
    return os.path.join(CACHE, fixture, FETCH_SPECS[fixture]["online_workspace"])
  if fixture in FETCH_SPECS:
    return os.path.join(CACHE, fixture, FETCH_SPECS[fixture]["workspace"])
  with open(os.path.join(GT_DIR, fixture + ".yaml"), encoding="utf-8") as fh:
    gt = yaml.safe_load(fh)
  return os.path.join(CACHE, fixture, gt.get("workspace", "."))


def _offline_estimate(fixture, workspace):
  """Run the pipeline offline over the workspace to count LLM calls.

  Uses a throwaway db so the real store is untouched. `fresh` is the
  count on the throwaway (cold) store; `warm` is the count of a second
  pipeline pass over the same throwaway store (incremental path).
  """
  with open(os.path.join(GT_DIR, fixture + ".yaml"), encoding="utf-8") as fh:
    gt = yaml.safe_load(fh)
  gt["name"] = fixture
  gt_ws = _fixture_workspace(gt)
  language = gt["language"]

  import tempfile
  with tempfile.TemporaryDirectory() as tmp:
    # Deliberately SQLite via the public seam: a throwaway counter
    # store in a tempdir — the estimate is backend-independent, and a
    # tempfile needs no config or server lifecycle.
    store = open_index_store("sqlite:" + os.path.join(tmp, "estimate.db"),
                             embedding_dimension=FakeLLM.FAKE_DIM)
    connects = []
    try:
      _index_package(store, fixture, gt_ws, language, connects)
      fresh = store_snapshot(store)
      stats2, _ = _index_package(store, fixture, gt_ws, language, connects)
    finally:
      store.close()
  fresh_calls = fresh["counts"]["symbols"]
  warm_calls = stats2.get("llm_calls", 0)
  return {"fresh": fresh_calls, "warm": warm_calls}


def cmd_score(args):
  """Golden query recall against an online-indexed store."""
  fixture = args.fixture or LANG_FIXTURES.get(args.lang)
  if fixture not in FIXTURE_SETS:
    print(f"unknown fixture {fixture!r}; known: {sorted(FIXTURE_SETS)}",
          file=sys.stderr)
    return 1
  language, query_name = FIXTURE_SETS[fixture]
  mode = getattr(args, "mode", "online")
  if mode == "online" and query_name in QUERIES_AGENT:
    query_set = QUERIES_AGENT[query_name]
  else:
    if mode == "online":
      print(
          f"note: no agent-style queries for {fixture!r}; "
          f"falling back to terse queries",
          file=sys.stderr)
    query_set = QUERIES[query_name]

  rows = []
  passed = 0
  for query, expected in query_set:
    result = _run_query(args.config, language, query, expected, args.limit,
                        args.timeout)
    note = result["error"] or (f"rank {result['rank']}" if result["rank"] else "miss")
    ok = result["rank"] is not None
    if ok:
      passed += 1
    rows.append({"query": query, "expected": expected, **result})
    print(f"[{'PASS' if ok else 'FAIL'}] {query!r} -> {expected} [{note}]")

  if args.json_out:
    parent = os.path.dirname(args.json_out)
    if parent:
      os.makedirs(parent, exist_ok=True)
    with open(args.json_out, "w", encoding="utf-8") as handle:
      json.dump({"passed": passed, "total": len(rows), "rows": rows}, handle, indent=1)
  print(f"\n{passed}/{len(rows)} queries recalled an expected symbol "
        f"in top-{args.limit}")
  return 0 if passed >= len(rows) * DEFAULT_RPM_GATE else 1


def _run_query(config, language, query, expected, limit, timeout):
  """Run one CLI search; return rank/top_hit/error details."""
  result = {"rank": None, "top_hit": None, "error": None}
  with tempfile.TemporaryDirectory() as tmpdir:
    out_path = os.path.join(tmpdir, "results.json")
    try:
      proc = subprocess.run([
          sys.executable, "-m", "ai_librarian.cli", "--config-file", config, "search",
          query, "--lang", language, "--limit",
          str(limit), "--output", out_path
      ],
                            capture_output=True,
                            text=True,
                            timeout=timeout,
                            cwd=ROOT)
    except subprocess.TimeoutExpired:
      result["error"] = "cli search timed out"
      return result
    if proc.returncode != 0:
      result["error"] = (proc.stderr or "").strip()[-300:] or \
          f"cli exited {proc.returncode}"
      return result
    try:
      with open(out_path, encoding="utf-8") as handle:
        payload = json.load(handle)
    except (OSError, ValueError) as error:
      result["error"] = f"invalid JSON from cli search: {error}"
      return result
  if not isinstance(payload, list):
    result["error"] = "cli search payload is not a list"
    return result
  names = [
      hit.get("qualified_name") if isinstance(hit, dict) else None for hit in payload
  ]
  if names:
    result["top_hit"] = names[0]
  for rank, name in enumerate(names, start=1):
    if name == expected:
      result["rank"] = rank
      break
  return result


# --------------------------------------------------------------------------
# entry
# --------------------------------------------------------------------------


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  sub = parser.add_subparsers(dest="command", required=True)

  p_fetch = sub.add_parser("fetch", help="clone/verify pinned fixtures")
  p_fetch.add_argument("fixtures", nargs="*")
  p_fetch.set_defaults(func=cmd_fetch)

  p_index = sub.add_parser("index", help="index a fixture")
  p_index.add_argument("--fixture", required=True)
  p_index.add_argument("--mode", choices=("offline", "online"), default="offline")
  p_index.add_argument("--config",
                       default="scripts/e2e/config.yaml",
                       help="config for online mode")
  p_index.add_argument("--workspace",
                       default=None,
                       help="override the indexed path (online mode)")
  p_index.add_argument("--fresh",
                       action="store_true",
                       help="delete the offline db before running")
  p_index.add_argument("--estimate",
                       action="store_true",
                       help="(offline) no-op: the estimate is always printed")
  p_index.add_argument("--dry-run",
                       action="store_true",
                       help="(online) print the plan, run nothing")
  p_index.add_argument("--yes",
                       action="store_true",
                       help="(online) skip the pre-flight cost gate")
  p_index.add_argument("--max-calls",
                       type=int,
                       default=50,
                       help="(online) warm-run LLM call budget before the "
                       "gate trips (default 50)")
  p_index.set_defaults(func=lambda a: cmd_index_offline(a)
                       if a.mode == "offline" else cmd_index_online(a))

  p_score = sub.add_parser("score", help="query-recall scoring (online)")
  p_score.add_argument("--fixture", default=None)
  p_score.add_argument("--mode",
                       choices=("offline", "online"),
                       default="online",
                       help="offline uses terse queries, online uses "
                       "agent-style queries when available")
  p_score.add_argument("--lang", default=None, help="legacy selector: python|cpp|sv")
  p_score.add_argument("--config", default="scripts/e2e/config.yaml")
  p_score.add_argument("--limit", type=int, default=5)
  p_score.add_argument("--timeout", type=int, default=120)
  p_score.add_argument("--json-out", default=None)
  p_score.set_defaults(func=cmd_score)

  args = parser.parse_args()
  return args.func(args)


if __name__ == "__main__":
  sys.exit(main())
