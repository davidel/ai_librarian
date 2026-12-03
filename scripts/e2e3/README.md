# e2e3 — offline parse + graph + store verification

End-to-end rig that runs the real `IndexPipeline` (no LLM, no network —
a socket spy fails the run on any connect attempt) over cached fixture
repositories, exports a normalized snapshot, and scores it against a
curated YAML ground truth. Exit code 0 iff every assertion passes.

Fetch fixtures first (shallow clones at pinned SHAs; re-runs are
offline no-ops that verify the cache has not drifted):

```sh
python3 scripts/e2e3/fetch_fixtures.py
```

Run the verification (repeat for each fixture; `--fresh` drops the
store first for a cold run):

```sh
python3 scripts/e2e3/run_offline.py --fixture attrs
python3 scripts/e2e3/run_offline.py --fixture fmt --fresh
```

Pin the landed C++ fixes on the real fmt corpus, both routes:

```sh
python3 scripts/e2e3/check_cpp_fixes.py --scenario all
```

## Dependencies

The rig runs on the project interpreter plus one package that is
deliberately NOT declared in `pyproject.toml`:

- `libclang-ng>=22.1` — optional semantic fallback backend for
  C++ files whose symbols are opened by macros (`FMT_BEGIN_NAMESPACE`
  and friends). The dependency line is commented out in
  `pyproject.toml` so the package stays installable without it; the
  pipeline degrades to the structural-only baseline when libclang is
  unreachable, and `check_cpp_fixes.py --scenario blocked` pins that
  degraded route.

Everything else (pyyaml, pytest, the editable install) is already part
of the environment used to develop the project.

## Blessed baselines (2026-12-03, local main)

Numbers below are frozen from verified `--fresh` (cold) runs on the
commits that landed the corresponding parsing changes; warm-run
timings are indicative and hardware-dependent.

| Fixture       | Checks | Symbols | Edges | Cold run (`--fresh`) | Warm run | sha       |
|---------------|--------|---------|-------|---------------------|----------|-----------|
| attrs         | 47/47  | —       | 100   | 7.8s                | ~1.6s    | cfc9a33b8 |
| fmt           | 40/40  | 2111    | 122   | 66.8s               | ~14.7s   | 50ba042c2 |
| nlohmann-json | 28/28  | 984     | 9     | 47.1s               | ~22.5s   | 9cca280a4 |
| requests      | 35/35  | 1000    | 304   | 11.6s               | ~3.0s    | 021dc729f |
| httpx         | 36/36  | 412     | 26    | 30.6s               | ~14.3s   | 26d48e067 |
| pydantic      | 41/41  | 1622    | 118   | ~93s                | ~54.5s   | 63bb6f491 |
| pybind11      | 37/37  | 1795    | 37    | 76.8s               | ~30.9s   | a2e59f0e7 |

Notes:

- attrs symbol counts are not frozen here on purpose: the fixture is
  pure Python and stable across commits, and its ground truth pins the
  per-file minima that matter. Freeze them in the table only when the
  attrs ground truth starts asserting a total.
- fmt cold vs warm: 2111 symbols, 122 unique edges both times, and the
  store-level `dep_tree_hash` is bit-identical across the runs
  (34132626…94019fe), so the pipeline is deterministic and idempotent.
  On the warm run 2099 of 2111 symbols were skipped as fresh.
- nlohmann-json exercises the cascade on a second macro-namespace
  shape (`NLOHMANN_JSON_NAMESPACE_BEGIN` = namespace + inline version
  namespace). Its structural parse does not total-loss, so rescue
  quality depends on the include-root fix in the clang backend: the
  wrapper TU needs `-I` against the package root to resolve the
  `<nlohmann/detail/...>` chain that defines the namespace macros.
  99.4% of qualified names carry the `::nlohmann` prefix.
- requests is the deps-first fixture: `deps: [urllib3, certifi, idna]`
  in its ground truth makes the runner index the providers first (the
  urllib3 provider is a curated consumer surface — contrib/ and http2/
  are pruned because their imports have no offline source). Its import
  verdicts resolve as `INTERNAL package:<provider>`, which is the
  resolvable-EXTERNAL contract of the deps-first lane, NOT the
  ecosystem-KNOWN lane.
- Shim files (zero symbols by design) are whitelisted per fixture:
  fmt `base.h`; attrs' five re-export modules; nlohmann-json's
  `macro_unscope.hpp` + vendored hedley headers; requests'
  `certs.py`/`packages.py` plus the providers' test shims;
  pybind11's `common.h`/`eigen.h` forwarding stubs (and NOT
  `detail/common.h`, an unrelated real 54KB header).
- pybind11 is the first fixture exercising file-relative quoted
  includes (`"exception_translation.h"` inside `detail/class.h`): the
  gate resolves those against the including file's directory via
  `resolve_file_relative` (bare spellings only; multi-segment quoted
  spellings and bracket includes match workspace-root anchors as
  before). <Python.h> resolves against the toolchain dir.
- `check_cpp_fixes.py` (both scenarios green as of this commit):
  9/9 structural (`blocked`) + 9/9 cascade. The blocked scenario runs
  a subprocess with a fake `clang` module in `sys.modules`, so it pins
  the degraded structural route without uninstalling libclang-ng.

## Regenerating baselines

If a commit intentionally changes parse behavior, re-run both fixtures
with `--fresh`, diff the exported snapshots under
`.chatty/scratch/e2e3/exports/`, re-curate the affected ground truth
(`scripts/e2e3/ground_truth/*.yaml`), and update the table above.
