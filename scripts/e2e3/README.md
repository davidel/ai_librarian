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

Pin the landed C++ fixes on the real fmt corpus:

```sh
python3 scripts/e2e3/check_cpp_fixes.py --scenario cascade
```

Estimate LLM calls (offline, no network — runs the pipeline with the
stub `FakeLLM` transport which records calls without contacting any
endpoint). `--fresh` drops the store for a cold run; warm runs reflect
freshness skips so `max_chat_calls` can drop below the symbol count:

```sh
python3 scripts/e2e3/run_offline.py --fixture attrs --estimate --fresh
python3 scripts/e2e3/run_offline.py --fixture abseil-cpp --estimate --fresh
```

Results are printed inline and appended to `.chatty/scratch/e2e3/exports/run_<fixture>.json`
under the `estimate` key (`max_chat_calls`, `symbol_count`, `deferred`).
Blessed cold-run estimates (2026-12-05):

| Fixture       | max_chat_calls | symbols | deferred | Notes |
|---------------|---------------:|--------:|---------:|-------|
| abseil-cpp    | 31754          | 31804   | 0        | large C++ lib, stress case |
| fmt           | 3079           | 3080    | 0        | header-only, macro namespaces |
| nlohmann-json | 1641           | 1657    | 0        | header-only, inline namespaces |
| pydantic      | 901            | 909     | 0        | Python, decorator stacks |
| httpx         | 571            | 571     | 0        | Python, deps-first chain |
| requests      | 323            | 323     | 0        | Python, deps-first consumer |
| attrs         | 247            | 250     | 0        | Python, pure re-export shims |
| pybind11      | 2641           | 2643    | 0        | C++ header-only, Python bindings |
| demo-bazel    | 3              | 3       | 0        | Bazel compile_commands discovery |
| sqlalchemy    | 10157          | 10161   | 0        | Python ORM; greenlet dep (deps-first) |
| benchmark     | 1826           | 1826    | 0        | C++ templates + macro registration |

## Dependencies

The rig runs on the project interpreter plus one package that is
deliberately NOT in the core `pyproject.toml` dependencies:

- `libclang-ng>=22.1` — the ONLY C++ parser. C++ indexing hard-requires
  it (a C++ package without it fails with an install hint); the
  dependency lives in the `[index]` extra so serving installs stay
  light. `check_cpp_fixes.py` pins the clang-route baseline.

Everything else (pyyaml, pytest, the editable install) is already part
of the environment used to develop the project.

## Blessed baselines (2026-12-05, compile-commands runner flip)

The runner now resolves `compile_commands.json` (shipped default
`auto`; `INDEXER_COMPILE_COMMANDS=off` reproduces the legacy heuristic
run for A/B). Golden `check_cpp_fixes.py --scenario cascade`
re-blessed 2345 → 2324 (environment/toolchain drift, reproduced
identically on pre-change main). All fixtures fetched at their pins
and re-run; snapshots regenerated `--fresh` for the Python set.

| Fixture       | Checks | Notes | sha       |
|---------------|--------|-------|-----------|
| demo-bazel    | 11/11  | New tracked fixture (`scripts/e2e3/fixtures/demo-bazel/`, no fetch step, drift-checked vs the GT content-hash pin): Bazel `rules_cc` workspace with a committed workspace-level DB. Real flags produce the define-gated `greet()` and the `main→greet` call edge; `off` scores 7/9 (negative-path A/B). | local |
| pybind11      | 36/36  | Header-only workspace: generation soft-falls back (`generate-failed` event); identical results with `off`. | a2e59f0e7 |
| fmt           | 40/40  | Full pass on the regenerated snapshot; GT anchor edges re-blessed to intra-core.h rows (old rows were toolchain drift). | 50ba042c2 |
| abseil-cpp    | 18/18  | Two new allowlist entries (see GT comment); pruned-corpus configure fails → honest heuristic fallback. | 255c84dad |
| nlohmann-json | 28/28  | Full pass once the fixture was actually fetched (earlier snapshot failures were unfetched-repo artifacts). | 9cca280a4 |
| attrs         | 47/47  | Python; unaffected. | cfc9a33b8 |
| requests      | 35/35  | Python; unaffected. | 021dc729f |
| httpx         | 36/36  | Python; unaffected. | 26d48e067 |
| pydantic      | 41/41  | Python; unaffected. | 63bb6f491 |
| pyyaml        | 27/27  | Python: dist `pyyaml` ≠ import `yaml`, `lib/` layout; optional C ext `yaml._yaml` resolves INTERNAL via the checked-in `_yaml` stub. 438 symbols / 406 edges. | 41309b0bc |
| spdlog        | 19/19  | C++: vendored fmt under `fmt/bundled/` (2947 symbols incl. `fmt::` namespace); optional Kafka/Mongo/systemd sinks pruned (no offline source). | 6fa36017c |
| simdjson      | 11/11  | C++: split-header tree only; `src/` kernel TUs pruned — their angle-bracket generic includes need a build-system `-I src` the offline adapter does not ingest (documented in GT). 947 symbols; 44 arch-dispatch shell headers explained zero-symbol. | 3240d55bc |
| ibex          | 26/26  | SV: packages + filelists; repo-root pruned build keeps vendored `prim_assert.sv`/`dv_fcov_macros.svh`, prunes DV/formal/vendor-test noise by basename. 717 symbols / 434 edges. | 71e3fedfa |
| verilog-ethernet | 21/21 | Pure-Verilog instantiation graph, `rtl/` only (lib/ cocotb out). 114 symbols / 96 edges. | 77320a947 |
| ama-riscv     | 29/29  | First SV fixture (SystemVerilog session adapter): 366 symbols / 160 edges, `connects=0`. TEMPORARY `workspace: "."` + gate unique-basename fallback for the `` `ifndef SYNT ``-guarded `ama_riscv_tb_defines.svh` include — proper adapter-owned roots designed in `docs/PROPER_MODULE_NAMESPACING.md`. | acbb8a4d9 |

## Blessed baselines (2026-12-04, walker-fix commit)

Numbers below are frozen from verified `--fresh` (cold) runs — index
store AND clang-session AST cache both dropped — on the commit that
landed the walker fixes (enum/ctor/dtor emission, definition-preferring
attribution). Warm-run timings are indicative and hardware-dependent.

| Fixture       | Checks | Symbols | Edges | Cold run (`--fresh`) | Warm run | sha       |
|---------------|--------|---------|-------|---------------------|----------|-----------|
| attrs         | 47/47  | 250     | 100   | 0.2s                | 0.1s     | cfc9a33b8 |
| fmt           | 40/40  | 3464    | 1081  | 7.0s                | 3.0s     | 50ba042c2 |
| nlohmann-json | 28/28  | 2003    | 820   | 4.4s                | 2.0s     | 9cca280a4 |
| requests      | 35/35  | 1000    | 304   | 0.3s                | 0.1s     | 021dc729f |
| httpx         | 36/36  | 2459    | 662   | 0.7s                | 0.2s     | 26d48e067 |
| pydantic      | 41/41  | 909     | 271   | 0.8s                | 0.2s     | 63bb6f491 |
| pybind11      | 36/36  | 2612    | 366   | 9.4s                | 5.5s     | a2e59f0e7 |
| abseil-cpp    | 18/18  | 32323   | 5568  | 208.1s              | 77.3s    | 255c84dad |

Notes:

- attrs symbol counts are not frozen here on purpose: the fixture is
  pure Python and stable across commits, and its ground truth pins the
  per-file minima that matter. Freeze them in the table only when the
  attrs ground truth starts asserting a total.
- fmt cold vs warm: 3464 symbols / 1081 edges both ways, and the
  store-level `dep_tree_hash` is bit-identical across the runs
  (6e5b58a2…5cff7c9), so the pipeline is deterministic and idempotent.
  The abseil fixture adds the load-bearing case for the session fold:
  its definition-preference keys are persisted as a cache side file and
  replayed on warm runs (never re-derived from re-opened ASTs, where
  lazy body deserialization can flip is_definition()), so cold and
  warm dep_tree_hash match bit-for-bit there too (d076b439…efec34d6a7).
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
- `check_cpp_fixes.py` (cascade green as of this commit): 16/16 checks.
  The blocked scenario was retired when C++ indexing made libclang
  mandatory — the structural route it pinned no longer exists.

## Regenerating baselines

If a commit intentionally changes parse behavior, re-run both fixtures
with `--fresh`, diff the exported snapshots under
`.chatty/scratch/e2e3/exports/`, re-curate the affected ground truth
(`scripts/e2e3/ground_truth/*.yaml`), and update the table above.
