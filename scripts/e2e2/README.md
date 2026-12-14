# e2e2 — end-to-end rig

Manual, full-stack experiment rig for ai-librarian: real CLI, real
index store, real LLM endpoints. Deliberately **not** an automated test
suite (that lives in `tests/python/`) — this is where new-model and
new-pipeline experiments run before anything graduates into unit tests.

## Layout

- `demo_repo/` — the fixture: a 15-file synthetic Python repo (nested
  packages, re-exports, dataclasses, Protocols, async, enum, module
  globals) covering every parsing feature, plus the two known-hard
  shapes (`BatchTask`, `HttpClient`). Ships **without** `.git` (a
  nested repo cannot be committed); create it once:
  `cd demo_repo && git init && git add -A && git commit -m fixture`
- `demo_repo_cpp/` — the C++ fixture: 12 files in one `netlab`
  namespace (split class decl/impl merge, a function template, enum
  class constants, a define, pure-virtual vs `override` vs `inline`
  methods, all four call kinds). Also ships **without** `.git`; same
  one-time `git init` dance applies.
- `config.example.yaml` — two-lane rig config (chat + explicit
  embedding lane); copy to `config.yaml` and adjust upstreams/paths.
  Local outputs go to `.chatty/scratch/e2e2/build/` (session scratch;
  the root `.gitignore` ignores `.chatty/`). Never put run artifacts
  in-tree under `scripts/e2e2/` — real DBs, env clones, and reports
  are binaries/generated content and belong in scratch only.
- `score_queries.py` — query-phase acceptance: fires the golden
  natural-language queries (15 Python, 14 C++, 12 SystemVerilog,
  10 each for the external fixtures below) through the CLI's own
  wiring and gates at 80% recall of the expected symbol in top-5,
  matched by exact `qualified_name` equality. `--fixture` picks the
  set explicitly (demo_repo, demo_repo_cpp, tiny-gpu, httpx, attrs,
  fmt, json); the legacy `--lang` still maps python=demo_repo,
  cpp=demo_repo_cpp, sv=tiny-gpu. The language is derived from the
  fixture and passed through to `cli search`.
- External fixtures (pinned clones in `.chatty/scratch/e2e3/repos/`
  via `scripts/e2e3/fetch_fixtures.py`): **httpx** and **attrs**
  (Python), **fmt** and **nlohmann-json** (C++). Python index roots
  no longer need care — the adapter derives the import roots from
  the tree (`src/`-layout gives `attr` from the repo root, so
  `attr._make.attrs` matches `import attr` wherever you anchor).
  C++ roots still matter — qualified names are minted relative to
  the indexed root: fmt at `include/fmt`, nlohmann-json at
  `include`. httpx additionally
  needs its provider chain indexed first (h11, certifi, idna, anyio,
  httpcore — see `scripts/e2e3/ground_truth/httpx.yaml`). These are
  real repos (250–2200 symbols): indexing costs minutes and hundreds
  to thousands of LLM calls, unlike the demo fixtures' seconds.
- Run artifacts (index DB, query reports, env clones) live under
  `.chatty/scratch/e2e2/build/` — session scratch, never committed
  and never in-tree; there is deliberately no `build/` entry
  under `scripts/e2e2/`.

## The embedding lane (F1)

A profile's `embedding:` block routes the embed lane explicitly: its
own model (plus optional comma `stack` — replicas of that one model on
different endpoints; mixed models are rejected at load), `base_url`,
`api_key`, `requests_per_minute`, `timeout_s`, `dimensions`
(Matryoshka-style API truncation, where supported — it becomes the
store width) and `client: openai|azure` (+ `api_version` for classic
Azure endpoints; Azure's `/openai/v1/` endpoint works with plain
`openai`), resolved against the `[providers.*]` registry exactly like
chat entries. The gateway builds
the lane from `embedding_stack`, gives it its own rate limiter, and
rotates within the lane on transport failures — the chat stack is
untouched by embed failures. Omitting the whole block shares the chat
model and stack (legacy behavior).

This replaces `ollama_shim.py`, which existed only because a profile
could not name a different embedding model (F1). With native per-lane
routing the shim had no reason to exist and is deleted.

Embedding model changes change the vector width (`nomic-embed-text`
768-dim -> `nemotron-3.5-embed-1b` 2048-dim): delete
`.chatty/scratch/e2e2/build/index.db` and reindex.
`indexer/pipeline.py` probes the live dimension at
startup and fails fast on mismatch.

## Runbook

All commands run from the **repository root** (config paths are
root-relative). The rig lives in `scripts/e2e2/`.

    # 0) one-time: fixture repo history (the pipeline needs origin_type=git)
    (cd scripts/e2e2/demo_repo && git init && git add -A && git commit -m fixture)
    (cd scripts/e2e2/demo_repo_cpp && git init && git add -A && git commit -m fixture)

    # 1) copy and adjust the rig config
    cp scripts/e2e2/config.example.yaml scripts/e2e2/config.yaml

    # 2) index the fixture (superproxy must be reachable). After an
    #    embedding model/dimension change:
    #    rm .chatty/scratch/e2e2/build/index.db first.
    python3 -m ai_librarian.cli --config-file scripts/e2e2/config.yaml \
        index scripts/e2e2/demo_repo

    # 2b) same for the C++ fixture; both fixtures may share one store
    #     (searches are language-scoped), or rm
    #     .chatty/scratch/e2e2/build/index.db and index one fixture
    #     at a time for isolated runs.
    python3 -m ai_librarian.cli --config-file scripts/e2e2/config.yaml \
        index scripts/e2e2/demo_repo_cpp

    # 3) acceptance: >= 80% of golden queries must recall their symbol
    #    (--lang cpp scores the C++ golden set)
    python3 scripts/e2e2/score_queries.py --config scripts/e2e2/config.yaml \
        --json-out .chatty/scratch/e2e2/build/query_results.json

    # 4) optional: eyeball individual symbols through the CLI
    python3 -m ai_librarian.cli --config-file scripts/e2e2/config.yaml \
        fetch-source "<symbol_id from search --output output>"

## External fixtures (httpx, attrs, fmt, nlohmann-json)

    # 0) fetch the pinned clones (SHA-verified, cached in scratch)
    python3 scripts/e2e3/fetch_fixtures.py --only httpx
    python3 scripts/e2e3/fetch_fixtures.py --only attrs
    python3 scripts/e2e3/fetch_fixtures.py --only fmt
    python3 scripts/e2e3/fetch_fixtures.py --only nlohmann-json
    # httpx providers first (deps-first gate invariant):
    for f in h11 certifi idna anyio httpcore; do
      python3 scripts/e2e3/fetch_fixtures.py --only $f; done

    # 1) index (roots per the Layout notes; all share the one store)
    python3 -m ai_librarian.cli --config-file scripts/e2e2/config.yaml \
        index .chatty/scratch/e2e3/repos/h11
    # ... certifi, idna, anyio, httpcore likewise ...
    python3 -m ai_librarian.cli --config-file scripts/e2e2/config.yaml \
        index .chatty/scratch/e2e3/repos/httpx
    python3 -m ai_librarian.cli --config-file scripts/e2e2/config.yaml \
        index .chatty/scratch/e2e3/repos/attrs
    python3 -m ai_librarian.cli --config-file scripts/e2e2/config.yaml \
        index .chatty/scratch/e2e3/repos/fmt/include/fmt
    python3 -m ai_librarian.cli --config-file scripts/e2e2/config.yaml \
        index .chatty/scratch/e2e3/repos/nlohmann-json/include

    # 2) score each fixture (>= 80% per set must recall in top-5)
    python3 scripts/e2e2/score_queries.py --config scripts/e2e2/config.yaml \
        --fixture httpx
    python3 scripts/e2e2/score_queries.py --config scripts/e2e2/config.yaml \
        --fixture attrs
    python3 scripts/e2e2/score_queries.py --config scripts/e2e2/config.yaml \
        --fixture fmt
    python3 scripts/e2e2/score_queries.py --config scripts/e2e2/config.yaml \
        --fixture json

## Environment-folder live validation

The `[environment]` block in `config.example.yaml` turns this rig
into the live-validation recipe for the environment-folder layer
(download-to-provision, source-env, header-env and the CMake
configure-env lever). The recipe
was validated against the operator's paired repos — `dcpl` and
`fast_tree` — pinned in `scripts/e2e3/fetch_fixtures.py`
(dcpl `3f10a43e5a98fa77a28ed2febb8e50a6b5f65d62`,
fast_tree `94c1a2c8073862e45bb11df3501ade21ce20e998`).

- **Empty env is the interesting case.** With an empty
  `.chatty/scratch/e2e2/build/env/` and `install_policy: "auto"`,
  indexing fast_tree captures the dcpl URL from its CMake
  `FetchContent` declaration and clones dcpl into
  `.chatty/scratch/e2e2/build/env/src/dcpl` itself. After a run,
  `.chatty/scratch/e2e2/build/env/.env-manifest.json` records each
  provisioned provider (`method`, `url`, `path`, `installed_at`)
  — inspect it to confirm what was fetched vs pre-provisioned.
- **KNOWN roots are not fetched.** Operator providers fire only
  on unresolvable external roots; pybind11/Eigen-class roots
  classify as known via compiler fallback, so pre-provision them
  by hand under `.chatty/scratch/e2e2/build/env/src/` (clone or
  copy) before indexing — the validated run did exactly this.
- **Deps-first ordering.** Index dcpl first (from the env tree
  once provisioned), then fast_tree, into the same store — the
  deps-first invariant the pipeline requires.
- **`build_policy: "auto"` enables the cmake build method**
  (clone + templated configure/build into
  `.chatty/scratch/e2e2/build/env/cmake/`), which executes
  upstream build code and is therefore opt-in separately from
  `install_policy`. It is covered by unit tests but had no live
  validation at the time of writing.
- Flip `install_policy` to `"auto"` in your copy of the config to
  reproduce the validated cold/warm runs; leave it `"never"` for
  the demo-repo rig above (no network, no installs).

## Recorded baselines

| run | chat model | index | score | notes |
|---|---|---|---|---|
| e2e1 (mimo) | local mimo | 47 symbols | 14/15 | pre-F6 queries; `constants.USER_AGENT` miss |
| e2e2 (OpenRouter) | `nvidia/nemotron-3.5-super-vl:free` | 53 symbols (6 `global`), 0 deferred | 14/15 | F6 **passing**; miss = `decorators.retry` |
| e2e2 (part. leg) | `baidu/ernie-5.5-flash-preview:free` | (same fixture) | — | 429 bursts absorbed by rotation |

Score variance warning: the gate involves LLM layers at *query* time
too (rewrite + rerank), so the same store can score differently across
runs. Same store/config re-run hours later: **11/15** (identical at
`--limit 10`), losing `httpcli.post_json`, `staticserver.serve`,
`colors`, `tlrcache.get` — the symbols whose summaries dropped fields
at index time. Preserve both run reports under `build/` when comparing
config/model changes; a single run is not a verdict. Per-query raw
`build/score_supervl_limit5_run1.json` (14/15),
`build/score_supervl_limit5_run2.json` (11/15).

C++ fixture baselines (first recorded run, 2026-12-02): 15/15 and
15/15 at top-10 across two `score_queries.py --lang cpp` runs
(run1/run2 JSONs were produced under the run's scratch build dir —
`.chatty/scratch/e2e2_cpp/build/score_cpp_limit10_run{1,2}.json` —
not the usual `build/`, since this verification round ran off-tree).
Indexed with the post-max_tokens-escalation gateway and the 4096 cap:
36 symbols, 36 LLM calls, 0 deferred, and — notably — zero
"empty reply" corrective rounds, which is what killed the previous
(live-fire) attempt at this fixture.

Exact-match scorer rework (2026-12-10): the scorer now passes
`--lang` to `cli search` and matches full qualified names by exact
equality, so prose substring matches and cross-separator luck no
longer count. The Python `colors` query now expects
`pkglab.colors.to_hex`, and the C++ set dropped the unindexable
`NETLAB_VERSION` macro (14 queries). Fresh combined index with
`deepseek/deepseek-v4.1-flash-1017:floor` chat +
`qwen/qwen3-embedding-4b` embeddings (2560-dim) scored **15/15
Python** and **14/14 C++** at top-5 (C++ `ConsoleSink::on_error`
landed at hit@3; all other hits hit@1). Older substring-matched
baselines above are not directly comparable.

External-fixture baselines (2026-12-14, same models, top-5):
**httpx 10/10** (9× hit@1), **attrs 10/10** (8× hit@1),
**fmt 10/10**, **nlohmann-json 10/10** (8× hit@1). Symbol counts at
index time: httpx chain per ground truth (600+), attrs 250,
fmt 2174, nlohmann-json 1327. C++ overloads indexed with `#N`
suffixes and template spellings (e.g. `fmt::formatter<E, ...>`) are
deliberately not golden targets — brittle across parser changes.

Known misses and candidates for improvement are tracked in the
embedding/pipeline discussion.
