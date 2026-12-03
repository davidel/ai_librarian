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

## Blessed baselines (2026-12-03, local main @ 550e5da)

Numbers below are frozen from verified `--fresh` (cold) runs on this
commit; warm-run timings are indicative and hardware-dependent.

| Fixture                    | Checks | Symbols | Edges | Cold run (`--fresh`) | Warm run | sha       |
|----------------------------|--------|---------|-------|---------------------|----------|-----------|
| attrs                      | 47/47  | —       | 100   | 7.8s                | ~1.6s    | cfc9a33b8 |
| fmt                        | 40/40  | 2111    | 122   | 66.8s               | ~14.7s   | 50ba042c2 |

Notes:

- attrs symbol counts are not frozen here on purpose: the fixture is
  pure Python and stable across commits, and its ground truth pins the
  per-file minima that matter. Freeze them in the table only when the
  attrs ground truth starts asserting a total.
- fmt cold vs warm: 2111 symbols, 122 unique edges both times, and the
  store-level `dep_tree_hash` is bit-identical across the runs
  (34132626…94019fe), so the pipeline is deterministic and idempotent.
  On the warm run 2099 of 2111 symbols were skipped as fresh.
- `stats["parse_errors"]` on fmt always reports `base.h` ("parsed but
  produced no symbols"): it is a pure include shim, not a parse
  failure, and `fmt.yaml` whitelists it in `allowed_zero_symbols`.
- attrs reports the same class of note for its five re-export modules
  (`converters.py`, `exceptions.py`, `filters.py`, `setters.py`,
  `validators.py`) — also whitelisted.
- `check_cpp_fixes.py` (both scenarios green as of this commit):
  9/9 structural (`blocked`) + 9/9 cascade. The blocked scenario runs
  a subprocess with a fake `clang` module in `sys.modules`, so it pins
  the degraded structural route without uninstalling libclang-ng.

## Regenerating baselines

If a commit intentionally changes parse behavior, re-run both fixtures
with `--fresh`, diff the exported snapshots under
`.chatty/scratch/e2e3/exports/`, re-curate the affected ground truth
(`scripts/e2e3/ground_truth/*.yaml`), and update the table above.
