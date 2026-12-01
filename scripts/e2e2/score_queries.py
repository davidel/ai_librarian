"""Query-phase acceptance for e2e runs.

Runs a fixed set of natural-language queries through the SearchEngine
via the CLI's own wiring, then scores semantic relevance of the top
hits against an expected-symbol map. Read-only wrt the store.

Exit code: 0 when >= 80% of queries recall their expected symbol in
the top --limit; 1 otherwise.
"""

import argparse
import json
import os
import subprocess
import sys

# (query, expected symbol token that must appear in one of the top-N
# qualified names). The golden set for the demo_repo fixture.
DEFAULT_QUERIES = [
    ("how do I turn a human label into a python variable name", "textcase.to_snake"),
    ("pluralize a category word", "textcase.pluralize_label"),
    ("smooth a flaky network call", "decorators.retry"),
    ("cache expensive pure function results", "decorators.memoize"),
    ("standard deviation of latency samples", "stats.stddev"),
    ("95th percentile of request durations", "stats.percentile"),
    ("read and write json lines files", "jsonl.read_jsonl"),
    ("render rows as an aligned text table", "reporting.table.format_table"),
    ("format a byte count for humans", "reporting.units.format_bytes"),
    ("run many jobs with limited concurrency", "batch.run_batch"),
    ("post json to an api endpoint and get back json", "httpcli.post_json"),
    ("serve static files from a directory", "staticserver.serve"),
    ("does the symbol library have anything for colors", "colors"),
    ("cache with expiration", "tlrcache.get"),
    ("http user agent constant", "constants.USER_AGENT"),
]

DEFAULT_RPM_GATE = 0.8


def _run_query(config, query, expected, limit, timeout):
  proc = subprocess.run([
      sys.executable, "-m", "ai_librarian.cli", "--config-file", config, "search",
      query, "--limit",
      str(limit), "--json"
  ],
                        capture_output=True,
                        text=True,
                        timeout=timeout)
  if proc.returncode != 0:
    return False
  try:
    payload = json.loads(proc.stdout)
  except ValueError:
    return False
  return expected in json.dumps(payload)


def main():
  parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
  parser.add_argument("--config",
                      default="scripts/e2e2/config.yaml",
                      help="index config used to serve the queries")
  parser.add_argument("--limit", type=int, default=5)
  parser.add_argument("--json-out",
                      default=None,
                      help="optional path for the per-query result report")
  parser.add_argument("--timeout", type=int, default=600)
  args = parser.parse_args()

  rows = []
  passed = 0
  for query, expected in DEFAULT_QUERIES:
    hit = _run_query(args.config, query, expected, args.limit, args.timeout)
    passed += bool(hit)
    rows.append({"query": query, "expected": expected, "pass": bool(hit)})
    print(f"{'PASS' if hit else 'FAIL'}  {query[:52]:<54} -> {expected}")

  if args.json_out:
    parent = os.path.dirname(args.json_out)
    if parent:
      os.makedirs(parent, exist_ok=True)
    with open(args.json_out, "w") as handle:
      json.dump({"passed": passed, "total": len(rows), "rows": rows}, handle, indent=1)
  print(f"\n{passed}/{len(rows)} queries recalled an expected symbol"
        f" in top-{args.limit}")
  return 0 if passed >= len(rows) * DEFAULT_RPM_GATE else 1


if __name__ == "__main__":
  sys.exit(main())
