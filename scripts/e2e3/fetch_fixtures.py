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
    # greenlet: C extension with Python surface under src/greenlet/.
    # Provides the `greenlet` module sqlalchemy imports at its top level;
    # indexed first per the deps-first invariant.
    "greenlet": {
        "url": "https://github.com/python-greenlet/greenlet",
        "sha": "feaadade2bc71dbfc2bf9e638fa44c053cd2bd21",
        "workspace": "src/greenlet",
    },
    # Python ORM with metaclasses, declarative_base, Column descriptors,
    # mixins, hybrid properties, and deep subpackage tree — exercises the
    # estimator on "enterprise Python" patterns absent from attrs/pydantic.
    # Dep: greenlet (indexed first via deps-first invariant).
    "sqlalchemy": {
        "url": "https://github.com/sqlalchemy/sqlalchemy",
        "sha": "6cd45888c0f7299125a137d9108c6eff4096561e",
        "workspace": "lib/sqlalchemy",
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
    # Operator's paired C++ repos: fast_tree FetchContent-declares
    # dcpl (its URL is captured automatically under
    # install_policy=auto). Pins match the scratch-validated
    # clones used for the live environment-folder validation
    # (see scripts/e2e2/README.md). Whole-repo workspaces: both
    # repos are mixed-layout (fast_tree adds a python/ tree).
    "dcpl": {
        "url": "https://github.com/davidel/dcpl.git",
        "sha": "3f10a43e5a98fa77a28ed2febb8e50a6b5f65d62",
        "workspace": ".",
    },
    "fast_tree": {
        "url": "https://github.com/davidel/fast_tree.git",
        "sha": "94c1a2c8073862e45bb11df3501ade21ce20e998",
        "workspace": ".",
    },
    # Headers-only C++ fixture: same include-root shape as fmt (the
    # workspace "include/pybind11" resolves its include root one level
    # up, so <pybind11/pybind11.h> self-includes map to workspace
    # files). Depends only on Python.h + the STL, so it needs no
    # provider packages.
    "pybind11": {
        "url": "https://github.com/pybind/pybind11",
        "sha": "a2e59f0e7065404b44dfe92a28aca47ba1378dc4",
        "workspace": "include/pybind11",
    },
    # Large real-world C++ fixture: the whole absl/ tree (hundreds of
    # headers) through one covering session parse — the canonical
    # stress case for the single-session extractor and, under
    # INDEXER_PARSE_POOL_SIZE>1, for the persistent parse pool.
    # Workspace is the repo root: abseil's own includes are written
    # "absl/..." from there.
    "abseil-cpp": {
        "url": "https://github.com/abseil/abseil-cpp",
        "sha": "255c84dadd029fd8ad25c5efb5933e47beaa00c7",
        "workspace": ".",
    },
    # SystemVerilog RISC-V core — the first SV fixture; exercises the
    # tree-sitter-systemverilog adapter end to end (modules,
    # interfaces, instantiations as call edges).
    # TEMPORARY (see docs/PROPER_MODULE_NAMESPACING.md): workspace is
    # the repo root because RTL files under src/ carry
    # `ifndef SYNT-guarded `include "ama_riscv_tb_defines.svh" whose
    # header lives in verif/; a src/-scoped workspace makes the gate
    # verdict it EXTERNAL_UNRESOLVABLE and refuse the run. Root scope
    # plus the temporary gate fallback (gate_stage.py) keeps every
    # include intra-package until the SV adapter gains proper
    # namespaced root detection.
    "ama-riscv": {
        "url": "https://github.com/AleksandarLilic/ama-riscv.git",
        "sha": "acbb8a4d925419f229bec667dc1abd16df314784",
        "workspace": ".",
    },
    # C++ microbenchmarking library: mixed header/source layout with
    # heavy templates and macro-heavy registration (BENCHMARK_REGISTER
    # etc.) — a different shape from fmt/nlohmann-json/pybind11.
    "benchmark": {
        "url": "https://github.com/google/benchmark",
        "sha": "a73f9b0ee6a15c0b1e5caea9a99f31a877ce7f60",
        "workspace": ".",
    },
    # Providing packages for the requests fixture: the deps-first
    # invariant requires urllib3/certifi/idna to be indexed BEFORE
    # requests (resolvable EXTERNAL verdicts point their providers at
    # these same-source trees).
    "httpcore": {
        "url": "https://github.com/encode/httpcore",
        "sha": "1851ac30900a38a9cef4e56975f40267352c6012",
        "workspace": ".",
    },
    "anyio": {
        "url": "https://github.com/agronholm/anyio",
        "sha": "afbe93ca9d0c447adf26e9c1715ac20870622bf2",
        "workspace": ".",
    },
    "h11": {
        "url": "https://github.com/python-hyper/h11",
        "sha": "1c5b07581f058886c8bdd87adababd7d959dc7ca",
        "workspace": ".",
    },
    # Providing packages for the httpx fixture: a nested deps-first
    # chain (httpx -> httpcore -> h11/certifi/idna; httpx -> anyio ->
    # idna) exercises transitive provider resolution and dep-tree
    # depth beyond the flat requests chain. Same pinned SHAs as the
    # httpx fixture consumer below.
    "httpx": {
        "url": "https://github.com/encode/httpx",
        "sha": "26d48e0634e6ee9cdc0533996db289ce4b430177",
        "workspace": "httpx",
    },
    "pydantic": {
        "url": "https://github.com/pydantic/pydantic",
        "sha": "63bb6f491de4de90d1caee8a6bc58294c7f6fbef",
        "workspace": "pydantic",
    },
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
    # PyYAML: dist name ("pyyaml") differs from the import package
    # ("yaml"); code lives under lib/yaml/ (not src/), and the pure-
    # Python tree imports the optional C extension yaml._yaml under
    # try/except — the optional-extension gate shape. Workspace is
    # lib/ so the package root anchor is the lib/yaml dir.
    "pyyaml": {
        "url": "https://github.com/yaml/pyyaml",
        "sha": "41309b0bcb4559edb1d691d47199035ef539d785",
        "workspace": "lib",
    },
    # spdlog: header/library duality (SPDLOG_HEADER_ONLY) plus a
    # VENDORED copy of fmt under include/spdlog/fmt/bundled/ — pins
    # duplicate-symbol handling for an in-tree vendored dependency.
    # Workspace is include/spdlog (the fmt-shape header root).
    "spdlog": {
        "url": "https://github.com/gabime/spdlog",
        "sha": "6fa36017cfd5731d617e1a934f0e5ea9c4445b13",
        "workspace": "include/spdlog",
    },
    # simdjson: split-header tree (include/) plus kernel TUs whose
    # angle-bracket generic includes need a build-system -I src the
    # offline adapter does not ingest — the ground truth prunes
    # src/ and documents the limitation; the amalgamation
    # singleheader/ is likewise pruned. Workspace is the repo root
    # with the pruning carried by the fixture YAML.
    "simdjson": {
        "url": "https://github.com/simdjson/simdjson",
        "sha": "3240d55bcc9070456b2eab65b9ae9bace3783d75",
        "workspace": ".",
    },
    # lowRISC ibex: real SystemVerilog packages (ibex_pkg) imported
    # from headers, multiple .f filelists with +incdir+ — the SV
    # declared-filelist ladder rung in anger. Workspace is the repo
    # root because the rtl/ core includes vendored prim/DV headers
    # (prim_assert.sv, dv_fcov_macros.svh) that live outside rtl/;
    # the fixture YAML prunes the DV/formal/vendor-test noise by
    # basename.
    "ibex": {
        "url": "https://github.com/lowRISC/ibex",
        "sha": "71e3fedfa3b7d244e871606832eeddeb0f243551",
        "workspace": ".",
    },
    # Pure-Verilog companions: dense instantiation graph (~100
    # modules), defines.vh includes — pre-package Verilog style,
    # complementing ibex's SV package style. Workspace is rtl/ (the
    # library surface; lib/ cocotb testbenches stay out).
    "verilog-ethernet": {
        "url": "https://github.com/alexforencich/verilog-ethernet",
        "sha": "77320a9471d19c7dd383914bc049e02d9f4f1ffb",
        "workspace": "rtl",
    },
}

CACHE = ".chatty/scratch/e2e3/repos"


def _run(cmd):
  subprocess.run(cmd, check=True)


def _peeled_commit(dest, ref):
  """Resolve a ref to its commit SHA.

  Pins may name an annotated-tag object (benchmark v1.6.0, greenlet
  2.0.2) rather than a commit, while HEAD is always a commit, so
  drift checks must compare peeled commits, not raw object IDs.
  """
  return subprocess.run(["git", "-C", dest, "rev-parse", f"{ref}^{{commit}}"],
                        capture_output=True,
                        text=True,
                        check=True).stdout.strip()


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
      actual = _peeled_commit(dest, "HEAD")
      expected = _peeled_commit(dest, spec["sha"])
      if actual != expected:
        print(f"{name}: cache drift: {actual} != {expected} "
              f"(pin {spec['sha']})",
              file=sys.stderr)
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
