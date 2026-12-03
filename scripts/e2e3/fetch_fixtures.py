#!/usr/bin/env python3
"""Fetch/cache the e2e3 fixture repos at pinned SHAs (shallow clones).

Cache lives in .chatty/scratch/e2e3/repos/<name> (gitignored). Re-runs
with an existing cache are offline no-ops: only the pinned SHA is
verified (raising loudly if the cache drifted).
"""

import argparse
import os
import subprocess
import sys

FIXTURES = {
    "attrs": {
        "url": "https://github.com/python-attrs/attrs",
        "sha": "cfc9a33b8f8624b8d02075b18a1984fa2f367377",
        "workspace": "src",
    },
    "requests": {
        "url": "https://github.com/psf/requests",
        "sha": "021dc729f0b71a3030cefdbec7fb57a0e80a6cfd",
        "workspace": ".",
    },
    "fmt": {
        "url": "https://github.com/fmtlib/fmt",
        "sha": "50ba042c25e6ba793bf3f4b1d64b644a2f97c87b",
        "workspace": "include/fmt",
    },
    "nlohmann-json": {
        "url": "https://github.com/nlohmann/json",
        "sha": "9cca280a4d0ccf0c08f47a99aa71d1b0e52f8d03",
        "workspace": "include",
    },
    # Providing packages for the requests fixture: the deps-first
    # invariant requires urllib3/certifi/idna to be indexed BEFORE
    # requests (resolvable EXTERNAL verdicts point their providers at
    # these same-source trees).
    # urllib3-core scope: contrib/ and http2/ are optional extras whose
    # imports (js, pyodide.ffi, OpenSSL, cryptography, h2) have no
    # Python source anywhere offline; requests imports none of them.
    # The pruning is materialized by run_offline.py (fixture caches
    # stay pristine); this is a curated requests-consumer surface, NOT
    # a claim that a full urllib3 checkout indexes clean.
    "urllib3": {
        "url": "https://github.com/urllib3/urllib3",
        "sha": "2458bfcd3dacdf6c196e98d077fc6bb02a5fc1df",
        "workspace": "src/urllib3",
        "prune": ["contrib", "http2"],
    },
    "certifi": {
        "url": "https://github.com/certifi/python-certifi",
        "sha": "325c2fde4f8eec10d682b09f3b0414dc05e69a81",
        "workspace": ".",
    },
    "idna": {
        "url": "https://github.com/kjd/idna",
        "sha": "729225d8b0c58bc66bb38d1d0faf281a757ece59",
        "workspace": ".",
    },
}

CACHE = ".chatty/scratch/e2e3/repos"


def _run(cmd):
  subprocess.run(cmd, check=True)


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--only", default=None, help="limit to one fixture name")
  parser.add_argument("--cache-root", default=CACHE)
  args = parser.parse_args()

  for name, spec in sorted(FIXTURES.items()):
    if args.only and name != args.only:
      continue
    dest = os.path.join(args.cache_root, name)
    if os.path.isdir(dest):
      head = subprocess.run(["git", "-C", dest, "rev-parse", "HEAD"],
                            capture_output=True,
                            text=True,
                            check=True)
      actual = head.stdout.strip()
      if actual != spec["sha"]:
        print(f"{name}: cache drift: {actual} != {spec['sha']}", file=sys.stderr)
        return 1
      print(f"{name}: cache OK ({actual[:12]})")
      continue
    os.makedirs(args.cache_root, exist_ok=True)
    print(f"{name}: cloning {spec['url']} at {spec['sha'][:12]}")
    _run(["git", "clone", "--no-checkout", spec["url"], dest])
    _run(["git", "-C", dest, "fetch", "--depth", "1", "origin", spec["sha"]])
    _run(["git", "-C", dest, "checkout", "FETCH_HEAD"])
  return 0


if __name__ == "__main__":
  sys.exit(main())
