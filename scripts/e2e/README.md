# e2e — unified end-to-end rig

One runner (`run.py`), one fixture registry (`fixtures.yaml`), two
transport modes: offline (stub gateway, zero cost, structural checks)
and online (real gateway + websearch through the production CLI).

## Layout

- `run.py` — the runner: `fetch` / `index` / `score` subcommands.
- `fixtures.yaml` — single source of truth: fetch pins (URL + SHA),
  provider workspaces/prunes for the deps-first invariant, and the
  golden query sets for online scoring.
- `ground_truth/` — per-fixture YAML: expected files, headline symbols,
  import verdicts, usage surface, anchor edges, store minimums.
- `offline_support.py` — the offline stub transport (FakeLLM seam) and
  the store snapshot exporter (deliberate rig-only direct SQLite read).

## Quick start

```sh
# 1. Clone/verify the pinned fixture repos (cached; re-runs verify only)
python3 scripts/e2e/run.py fetch [names...]

# 2. Index — OFFLINE (no network, no cost, structural checks)
python3 scripts/e2e/run.py index --fixture fmt --mode offline --fresh

# 2. Index — ONLINE (real gateway + websearch via the real CLI)
#    A pre-flight offline estimate runs first: if a WARM re-index is
#    estimated above --max-calls (default 50), the run aborts —
#    freshness should make warm runs nearly free; a large warm estimate
#    means a bug. --yes skips the gate, --dry-run runs nothing.
python3 scripts/e2e/run.py index --fixture fmt --mode online \
    --config scripts/e2e/config.yaml --dry-run
python3 scripts/e2e/run.py index --fixture fmt --mode online \
    --config scripts/e2e/config.yaml

# 3. Score — golden query recall against an ONLINE-indexed store
#    (pass gate: >= 80% of queries recall the expected symbol in top-5)
python3 scripts/e2e/run.py score --fixture fmt --config scripts/e2e/config.yaml
```

## Modes

**Offline** (`--mode offline`, default): runs the real `IndexPipeline`
with the stub gateway. A socket spy FAILS the run on any connect
attempt, so "no network" is enforced, not assumed. Structural checks
against `ground_truth/<fixture>.yaml`: file walk, parse health,
headline symbols, import verdicts, usage surface, anchor edges, store
minimums, zero deferred symbols, zero websearch calls. The offline
LLM-call estimate is always printed (`max_chat_calls`) — use it as the
free pre-flight cost probe before any online run.

**Online** (`--mode online`): indexes through the real CLI with the
real gateway + websearch, exactly as production runs. The pre-flight
offline estimate reports fresh vs warm call counts before anything is
spent.

**Score** (online store): golden natural-language queries through the
CLI's own search wiring; expected symbols matched by exact
`qualified_name`. `--lang python|cpp|js|sv` selects the legacy demo
fixtures (`demo_repo`, `demo_repo_cpp`, `demo-js`, `tiny-gpu`).

## Fixtures

Fetchable repos live in `fixtures.yaml` under `fetch:` (URL + pinned
SHA; the cache is drift-checked on every fetch). Dependency providers
(`providers:`) are materialized pruned copies under BUILD and indexed
BEFORE their consumers in the same store. Tracked in-repo fixtures
(`scripts/e2e/fixtures/<name>/`) need no fetch step.

External-fixture baselines at index time: httpx 600+, attrs 250,
fmt 2174, nlohmann-json 1327. C++ overloads indexed with `#N`
suffixes and template spellings are deliberately not golden targets —
brittle across parser changes.

## Notes

- The online default workspace per fixture comes from the registry
  (`online_workspace` overrides `workspace`). Qualified names are minted
  relative to the indexed root: fmt at `include/fmt`, httpx at the repo
  root (importable `httpx.` prefix), attrs at `src/`.
- Offline dbs/exports live under `.chatty/scratch/e2e/` (gitignored).
- `run.py index --fixture X --mode offline --fresh` deletes the offline
  db first; without `--fresh` the run is incremental (freshness-aware).
