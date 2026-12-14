"""Query-phase acceptance for e2e runs.

Runs a fixed set of natural-language queries through the SearchEngine
via the CLI's own wiring, then scores semantic relevance of the top
hits against an expected-symbol map. Read-only wrt the store.

--lang selects the golden query set and is passed through to the CLI
(the config must have indexed that fixture).

Expected symbols are full qualified names (``pkglab.…`` for Python,
``netlab::…`` for C++, bare module names for SystemVerilog) matched by
exact equality against the
structured ``qualified_name`` of each hit — never as substrings of the
serialized payload, so prose mentions in summaries cannot false-pass
and separators are never normalised across languages.

Exit code: 0 when >= 80% of queries recall their expected symbol in
the top --limit; 1 otherwise.
"""

import argparse
import json
import os
import subprocess
import sys

# (query, expected full qualified name that must appear exactly among
# the top-N hits). The golden set for the demo_repo fixture.
DEFAULT_QUERIES = [
    ("how do I turn a human label into a python variable name",
     "pkglab.textcase.to_snake"),
    ("pluralize a category word", "pkglab.textcase.pluralize_label"),
    ("smooth a flaky network call", "pkglab.decorators.retry"),
    ("cache expensive pure function results", "pkglab.decorators.memoize"),
    ("standard deviation of latency samples", "pkglab.stats.stddev"),
    ("95th percentile of request durations", "pkglab.stats.percentile"),
    ("read and write json lines files", "pkglab.jsonl.read_jsonl"),
    ("render rows as an aligned text table", "pkglab.reporting.table.format_table"),
    ("format a byte count for humans", "pkglab.reporting.units.format_bytes"),
    ("run many jobs with limited concurrency", "pkglab.batch.run_batch"),
    ("post json to an api endpoint and get back json", "pkglab.httpcli.post_json"),
    ("serve static files from a directory", "pkglab.staticserver.serve"),
    ("convert a color name to its hex value", "pkglab.colors.to_hex"),
    ("cache with expiration", "pkglab.tlrcache.get"),
    ("http user agent constant", "pkglab.constants.USER_AGENT"),
]

# The golden set for the demo_repo_cpp fixture. Expectations are full
# ``netlab::``-prefixed qualified names (the libclang spelling); the
# old bare-token form also matched header/impl variants by luck, but
# exact matching keeps the scorer honest about what was retrieved.
# No macro (#define) expectations: libclang extraction does not index
# MACRO_DEFINITION cursors, so NETLAB_VERSION is not an indexed symbol.
QUERIES_CPP = [
    ("cut a string to width with a trailing ellipsis", "netlab::truncate"),
    ("render a truncation policy as a short human label", "netlab::to_label"),
    ("normalize a measured byte transfer to a per-second rate",
     "netlab::ByteRate::per_second"),
    ("ceiling on concurrent fetch workers", "netlab::kMaxConcurrency"),
    ("keep a requested worker rate inside the configured ceiling",
     "netlab::clamp_rate"),
    ("which wire fields does the librarian store from a reply", "netlab::Response"),
    ("send a json payload to an endpoint please", "netlab::HttpClient::post"),
    ("exponential delay before the next transport attempt",
     "netlab::HttpClient::retry_backoff"),
    ("bounded admission gate for retried work", "netlab::RetryQueue::admit"),
    ("build a retry policy without instantiating the transport", "netlab::make_policy"),
    ("record that n bytes crossed the transport", "netlab::TelemetrySink::on_bytes"),
    ("console implementation printing byte events and failures",
     "netlab::ConsoleSink::on_error"),
    ("serialize a payload into wire fields for the transport",
     "netlab::HttpClient::serialize"),
    ("report whether the transport client is healthy", "netlab::HttpClient::healthy"),
]

# tiny-gpu (https://github.com/adam-maj/tiny-gpu) — the SV golden set.
# The config must have indexed that repo; expected symbols are the bare
# module names (SV symbols carry no package prefix in qualified_name).
QUERIES_SV = [
    ("top level module wiring cores dispatch and memory controllers", "gpu"),
    ("arithmetic logic unit ADD SUB MUL DIV operations", "alu"),
    ("register file holding per-thread registers", "registers"),
    ("program counter increments to next instruction", "pc"),
    ("instruction fetch from program memory", "fetcher"),
    ("instruction decoder selecting operation controls", "decoder"),
    ("load store unit data memory access", "lsu"),
    ("debug control register interface", "dcr"),
    ("dispatch assigns blocks to cores resets idle cores", "dispatch"),
    ("memory controller arbitrates read write requests", "controller"),
    ("scheduler FSM sequencing core blocks IDLE FETCH DECODE", "scheduler"),
    ("compute core FSM FETCH DECODE REQUEST EXECUTE", "core"),
]

DEFAULT_RPM_GATE = 0.8


def _run_query(config, language, query, expected, limit, timeout):
  """Run one CLI search; return rank/top_hit/error details.

  The expected symbol passes only on exact equality with a hit's
  structured ``qualified_name`` (list position = 1-based rank). CLI
  failures surface as ``error`` instead of a silent miss.
  """
  result = {"rank": None, "top_hit": None, "error": None}
  proc = subprocess.run([
      sys.executable, "-m", "ai_librarian.cli", "--config-file", config, "search",
      query, "--lang", language, "--limit",
      str(limit), "--json"
  ],
                        capture_output=True,
                        text=True,
                        timeout=timeout)
  if proc.returncode != 0:
    detail = (proc.stderr or proc.stdout or "").strip()
    result["error"] = detail[-500:] if detail else f"cli exited {proc.returncode}"
    return result
  try:
    payload = json.loads(proc.stdout)
  except ValueError as error:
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
  parser.add_argument("--lang",
                      choices=("python", "cpp", "sv"),
                      default="python",
                      help="golden query set / fixture under test "
                      "(python=demo_repo, cpp=demo_repo_cpp, sv=tiny-gpu)")
  args = parser.parse_args()

  queries = {"python": DEFAULT_QUERIES, "cpp": QUERIES_CPP, "sv": QUERIES_SV}[args.lang]
  rows = []
  passed = 0
  for query, expected in queries:
    outcome = _run_query(args.config, args.lang, query, expected, args.limit,
                         args.timeout)
    rank = outcome["rank"]
    passed += rank is not None
    rows.append({
        "query": query,
        "expected": expected,
        "language": args.lang,
        "pass": rank is not None,
        "rank": rank,
        "top_hit": outcome["top_hit"],
        "error": outcome["error"],
    })
    if rank is not None:
      note = f"hit@{rank}"
    elif outcome["error"]:
      note = f"error: {outcome['error'][:80]}"
    else:
      note = f"miss (top: {outcome['top_hit']})"
    print(f"{'PASS' if rank is not None else 'FAIL'}  {query[:52]:<54}"
          f" -> {expected} [{note}]")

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
