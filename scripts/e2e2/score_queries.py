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

--fixture selects the golden set explicitly (demo_repo, demo_repo_cpp,
tiny-gpu, httpx, attrs, fmt, json); --lang is the legacy selector,
mapped fixture-for-fixture (python=demo_repo, cpp=demo_repo_cpp,
sv=tiny-gpu). The external fixtures (httpx, attrs, fmt, json) are the
pinned e2e3 repos — fetch them with scripts/e2e3/fetch_fixtures.py and
index their workspace roots first (see README.md).
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile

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

# httpx (encode/httpx @ 26d48e0) — indexed at the repo ROOT, so names
# carry the importable `httpx.` prefix (httpx._client.Client, ...).
# Provider chain (h11/certifi/idna/anyio/httpcore) must be indexed
# first for the import gate; see README.md.
QUERIES_HTTPX = [
    ("synchronous HTTP client class holding transports configuration "
     "headers authentication base_url", "httpx._client.Client"),
    ("build and send an HTTP request with method url headers",
     "httpx._client.Client.request"),
    ("stream a response as a context manager without loading it all "
     "into memory", "httpx._api.stream"),
    ("HTTP response object with status code headers and content",
     "httpx._models.Response"),
    ("HTTP request object carrying method url and headers", "httpx._models.Request"),
    ("case-insensitive multi-value HTTP headers container", "httpx._models.Headers"),
    ("parse and normalize a URL with host port and query", "httpx._urls.URL"),
    ("timeout configuration for connect read write pool", "httpx._config.Timeout"),
    ("connection pool limits max connections keep-alive", "httpx._config.Limits"),
    ("top-level httpx get helper for a quick HTTP GET request", "httpx._api.get"),
]

# attrs (python-attrs/attrs @ cfc9a33) — indexed at the src/ workspace
# root (where `import attr` resolves), so names are attr._make.attrs
# etc. Indexing the repo root instead mints a bogus `src.` prefix.
QUERIES_ATTRS = [
    ("class decorator that generates init repr and equality from fields",
     "attr._make.attrs"),
    ("declare a single attribute field with a default value", "attr._make.attrib"),
    ("copy an attrs instance with some fields replaced", "attr._make.evolve"),
    ("inspect the defined fields of an attrs class", "attr._make.fields"),
    ("convert an attrs instance to a plain dict recursively", "attr._funcs.asdict"),
    ("check that a value is an instance of a given type raising "
     "TypeError otherwise", "attr.validators.instance_of"),
    ("metadata describing one attribute of an attrs class with name "
     "type default validator converter", "attr._make.Attribute"),
    ("dynamically create a new attrs class at runtime", "attr._make.make_class"),
    ("mapping of field name to Attribute for an attrs class", "attr._make.fields_dict"),
    ("validate an attrs instance field by field running validators",
     "attr._make.validate"),
]

# fmt (fmtlib/fmt @ 50ba042) — workspace include/fmt, symbols carry the
# ::fmt:: qualified names from the libclang rescue path. Overloaded
# print/vformat variants are indexed with #N suffixes (brittle), so
# expectations target the stably-named symbols only.
QUERIES_FMT = [
    ("format a string with positional arguments like printf", "fmt::vsprintf"),
    ("compile-time checked format string producing a formatted string", "fmt::format"),
    ("type-erased writer class format_context output accumulator", "fmt::writer"),
    ("write formatted output to a file stream", "fmt::fprintf"),
    ("format with runtime-checked format string and arguments", "fmt::runtime"),
    ("join a range of values into one formatted string", "fmt::join"),
    ("formatter for std::chrono duration and time point values",
     "fmt::detail::duration_formatter"),
    ("print formatted text with color and emphasis styles", "fmt::styled"),
    ("printf-style formatting with C varargs", "fmt::printf"),
    ("context carrying formatter output and locale during formatting",
     "fmt::format_context"),
]

# nlohmann-json (nlohmann/json @ 9cca280) — workspace include/, class
# is nlohmann::basic_json (aka nlohmann::json).
QUERIES_JSON = [
    ("test whether a JSON value is a number integer float",
     "nlohmann::basic_json::is_number"),
    ("test whether a JSON value is an array or object structure",
     "nlohmann::basic_json::is_array"),
    ("parse JSON text into a value", "nlohmann::basic_json::parse"),
    ("serialize a JSON value to a string", "nlohmann::basic_json::dump"),
    ("check whether a JSON object contains a key", "nlohmann::basic_json::contains"),
    ("the basic_json class template that is the core JSON value type",
     "nlohmann::basic_json"),
    ("get a typed value out of a JSON node", "nlohmann::basic_json::get"),
    ("erase an element from a JSON array or object", "nlohmann::basic_json::erase"),
    ("iterate over the key value pairs of a JSON object",
     "nlohmann::basic_json::items"),
    ("test whether a JSON value is a string", "nlohmann::basic_json::is_string"),
]

# query-set name -> (language passed to CLI search, golden queries).
# --lang keeps its legacy meaning (python/cpp/sv fixtures); --fixture
# selects any of these by fixture name.
FIXTURE_SETS = {
    "demo_repo": ("python", DEFAULT_QUERIES),
    "demo_repo_cpp": ("cpp", QUERIES_CPP),
    "tiny-gpu": ("sv", QUERIES_SV),
    "httpx": ("python", QUERIES_HTTPX),
    "attrs": ("python", QUERIES_ATTRS),
    "fmt": ("cpp", QUERIES_FMT),
    "json": ("cpp", QUERIES_JSON),
}
LANG_FIXTURES = {"python": "demo_repo", "cpp": "demo_repo_cpp", "sv": "tiny-gpu"}

DEFAULT_RPM_GATE = 0.8


def _run_query(config, language, query, expected, limit, timeout):
  """Run one CLI search; return rank/top_hit/error details.

  The expected symbol passes only on exact equality with a hit's
  structured ``qualified_name`` (list position = 1-based rank). CLI
  failures surface as ``error`` instead of a silent miss.
  """
  result = {"rank": None, "top_hit": None, "error": None}
  with tempfile.TemporaryDirectory() as tmpdir:
    out_path = os.path.join(tmpdir, "results.json")
    proc = subprocess.run([
        sys.executable, "-m", "ai_librarian.cli", "--config-file", config, "search",
        query, "--lang", language, "--limit",
        str(limit), "--output", out_path
    ],
                          capture_output=True,
                          text=True,
                          timeout=timeout)
    if proc.returncode != 0:
      detail = (proc.stderr or proc.stdout or "").strip()
      result["error"] = detail[-500:] if detail else f"cli exited {proc.returncode}"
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
                      default=None,
                      help="legacy fixture selector (python=demo_repo, "
                      "cpp=demo_repo_cpp, sv=tiny-gpu); --fixture wins "
                      "when both are given")
  parser.add_argument("--fixture",
                      choices=sorted(FIXTURE_SETS),
                      default=None,
                      help="golden query set / fixture under test")
  args = parser.parse_args()

  fixture = args.fixture or LANG_FIXTURES[args.lang or "python"]
  language, queries = FIXTURE_SETS[fixture]
  rows = []
  passed = 0
  for query, expected in queries:
    outcome = _run_query(args.config, language, query, expected, args.limit,
                         args.timeout)
    rank = outcome["rank"]
    passed += rank is not None
    rows.append({
        "query": query,
        "expected": expected,
        "language": language,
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
