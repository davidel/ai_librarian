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
- `config.example.yaml` — lane-split rig config; copy to `config.yaml`
  and adjust upstreams/paths. Local outputs go to `build/` (gitignored).
- `ollama_shim.py` — the F1 lane-splitter (see below).
- `score_queries.py` — query-phase acceptance: fires 15 golden
  natural-language queries through the CLI's own wiring and gates at
  80% recall of the expected symbol in top-5.
- `inspect_store.py` — read-only SQLite peeks (packages, symbols,
  deferred, kv records) for any index DB.
- `build/` — local artifacts (index DB, query reports); not committed.

## Why the shim exists (F1)

A profile has a single `base_url`/model stack that the gateway shares
between chat and embeddings, but the experiment needs chat on
superproxy `/openrouter` (free-tier models, key injected server-side)
and embeddings on a local Ollama fork (`nomic-embed-text`, 768-dim, a
separate native `/api/embed` endpoint with a different response shape).
`ollama_shim.py` is one OpenAI-compatible endpoint at
`127.0.0.1:18622/v1` that splits the lanes and enforces the free-tier
global ceiling. Its parameterized form:

    python3 scripts/e2e2/ollama_shim.py \
        --chat-upstream http://172.17.0.1:9400/openrouter \
        --embed-upstream http://172.17.0.1:35503 --embed-model nomic-embed-text \
        --listen 127.0.0.1:18622 --rpm 40

Removal is tracked in `docs/EMBEDDING_REVISION.md` ("A-side note"):
either per-lane embedding config ships natively, or the second upstream
is deleted in favor of a local embedder.

## Runbook

All commands run from the **repository root** (config paths are
root-relative). The rig lives in `scripts/e2e2/`.

    # 0) one-time: fixture repo history (the pipeline needs origin_type=git)
    (cd scripts/e2e2/demo_repo && git init && git add -A && git commit -m fixture)

    # 1) copy and adjust the rig config
    cp scripts/e2e2/config.example.yaml scripts/e2e2/config.yaml

    # 2) start the lane shim (and have superproxy + Ollama reachable)
    python3 scripts/e2e2/ollama_shim.py &

    # 3) index the fixture
    python3 -m ai_librarian.cli --config-file scripts/e2e2/config.yaml \
        index scripts/e2e2/demo_repo

    # 4) acceptance: >= 80% of golden queries must recall their symbol
    python3 scripts/e2e2/score_queries.py --config scripts/e2e2/config.yaml \
        --json-out scripts/e2e2/build/query_results.json

    # 5) optional: eyeball the store
    python3 scripts/e2e2/inspect_store.py --db scripts/e2e2/build/index.db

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
reports: `build/score_supervl_limit5_run1.json` (14/15),
`build/score_supervl_limit5_run2.json` (11/15).

Known misses and candidates for improvement are tracked in the
embedding/pipeline discussion (`docs/EMBEDDING_REVISION.md`).
