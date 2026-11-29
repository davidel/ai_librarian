# ai_librarian

[![CI](https://github.com/davidel/ai_librarian/actions/workflows/ci.yml/badge.svg)](https://github.com/davidel/ai_librarian/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

Give your AI coding agent a librarian: a durable, searchable index of your
private code, so it stops reinventing utilities that already exist.

## What is `ai_librarian`?

LLMs know the standard libraries and mainstream ecosystems — `numpy`,
`pandas`, PyTorch, C++ `std` and `boost` — because that knowledge is in their
training data. But the moment a task touches **your** code — an internal
monorepo, a private library, a niche in-house framework — the model has no
idea any of it exists. Asked to parse a proprietary log format or call an
internal RPC client, it does what it can: it reinvents the utility, badly,
and now you own a second, divergent implementation.

This is not a recall problem; it is a **knowledge** problem. Retrieving raw
code files into the agent's context (grep, embeddings over sources, "paste
the repo") does not fix it: the agent still has to read hundreds of files to
learn that `yourpkg.io.load_parquet` exists and does exactly what was asked.
That reading costs context tokens on every task, and context is the agent's
most constrained resource.

`ai_librarian` solves it by turning your code into **pre-digested knowledge**,
built once and queried thousands of times:

1. **Index time.** The indexer walks a repository, parses every source file
   with tree-sitter, and produces a durable record per symbol — qualified
   name, signature, coordinates, resolved call dependencies. On top of that
   skeleton, an LLM generates the semantic layer: a one-line summary, a
   detailed description, and 5–8 domain keywords per symbol. Everything
   load-bearing is deterministic (content hashes, symbol IDs, invalidation
   rules); only the descriptive prose is LLM-authored. **The LLM proposes,
   deterministic rules dispose.**
2. **Query time.** The agent asks in natural language — *"read this Parquet
   file with column pruning"* — and gets back a handful of **compact metadata
   cards** (`symbol_id`, signature, summary, package), not source text.
   Retrieval is hybrid (full-text BM25 + embeddings) with LLM-assisted query
   rewriting and reranking; every LLM stage degrades gracefully to plain
   retrieval if the LLM is absent or failing.

The two-phase contract keeps the agent's context small:

- **`search_library`** — intent in, metadata cards out. Small, fixed-size,
  source-free. The agent decides *whether* something is relevant from a few
  dozen tokens per candidate.
- **`fetch_symbol_source`** — one `symbol_id` in, exactly one symbol's source
  out (local file text when a source root is configured, otherwise a
  GitHub/GitLab viewer URL, otherwise an explicit `unavailable`). The agent
  pays for source code only for the symbol it actually chose, instead of
  ingesting whole files to find one function.

The result ships as a Python library, a CLI, and an **MCP server** (stdio)
exposing exactly those two tools, so a coding agent can plug in with a
one-line client config. Storage is a single SQLite file (FTS5 + vector
index + symbol graph) — no services to run.

### Status

Pre-1.0 and moving fast, but honest about what exists:

- **Works today:** indexing (`index`, `auto-index` with automatic
  dependency-package discovery and the websearch lane for unresolvable
  imports), the full query pipeline, `fetch_symbol_source` with
  local/URL/unavailable fallback, the MCP stdio server, the CLI
  subcommands. Every phase ships with its test suite; CI runs it on
  every push.
- **Next:** see the [roadmap](docs/roadmap.md) — the open verification
  items and their triggers — plus a stabilized CLI with a proper
  example-driven usage guide (this README's examples section is
  deliberately deferred until the surface stops moving).
- **Conditional:** C++ acceleration modules — only if profiling shows the
  Python path is too slow (tree-sitter and sqlite-vec already execute in
  compiled C underneath).

## Using it

> The CLI is still stabilizing; a full example-driven usage guide will
> replace this section once it does.

Install:

```Shell
pip install git+https://github.com/davidel/ai_librarian.git
# MCP server support:
pip install 'ai-librarian[mcp] @ git+https://github.com/davidel/ai_librarian.git'
# Development install (tests, linter, formatter):
pip install -e '.[dev]'
```

Point it at an LLM with a config file (see
[`config.example.toml`](config.example.toml) for every knob; precedence is
CLI flags > `AI_LIBRARIAN_*` env vars > file > defaults):

```Shell
export AI_LIBRARIAN_CONFIG=~/etc/ai_librarian.toml
```

Index a library (local path or git URL; `auto-index` additionally discovers
and indexes EXTERNAL-imported dependency packages):

```Shell
ai-librarian auto-index ~/code/mylib
```

Search it from the shell:

```Shell
ai-librarian search "parse a binary log record with a checksum"
ai-librarian search "read parquet with column pruning" --limit 5 --json
ai-librarian fetch-source mypkg.io.load_parquet --with-deps
```

Exit codes for query commands: `0` success, `1` refused (empty index or
unknown `symbol_id`), `2` invalid query. `--json` emits exactly the same
documents the MCP tools return — the two surfaces cannot drift.

Expose it to a coding agent over MCP — the server speaks stdio, reads the
same config, and logs only to stderr:

```Shell
ai-librarian-mcp
```

Example client registration (Claude Desktop-style; adapt it to your
client's conventions):

```JSON
{
  "mcpServers": {
    "ai_librarian": {
      "command": "ai-librarian-mcp",
      "env": { "AI_LIBRARIAN_CONFIG": "/home/you/etc/ai_librarian.toml" }
    }
  }
}
```

The agent then gets two tools: `search_library(query, limit, rewrite,
rerank)` and `fetch_symbol_source(symbol_id, include_internal_deps)` —
the same knobs as the CLI subcommands.

## Architecture

Component map (all under `src/ai_librarian/`):

- **`parsing/`** — tree-sitter language adapters. Each adapter extracts
  symbols (qualified names, signatures, line coordinates), resolved calls,
  and imports, and computes the `normalized_hash`: a hash over a
  serialization from which comments, whitespace, and docstrings are stripped
  — so reformatting never invalidates the index, but any semantic edit does.
- **`storage/`** — SQLite via `open_index_store()`. Tables for packages and
  symbols (coordinates + `normalized_hash`), the symbol graph (resolved
  dependency edges), FTS5 full-text over summaries/keywords/signatures, and
  a `vec0` vector table. A package is identified by
  `package_id = <protocol>:<relative_path>`; a symbol is anchored by its
  `(package, relative_path, start_line, end_line)` coordinates. An
  in-memory mode (`:memory:`) exists for tests.
- **`llm/`** — the gateway. One OpenAI-compatible profile drives all stages
  (indexer and query LLMs share it in v1). A model *stack* is tried in
  order: on transport failure the next entry is rotated in, with per-entry
  cool-off and automatic re-promotion of the primary once it recovers; a
  token-bucket rate limiter spaces calls; `chat_json` retries malformed
  JSON with validator feedback. A missing/failed LLM is a degradation, not
  an error, at query time.
- **`indexer/`** — the `IndexPipeline`. Walks source files, stamps them,
  parses, hashes, generates install specs and per-symbol semantic metadata
  through the gateway, and persists everything. Failures are
  logged+counted, never raised mid-run; a run ends with a failure tally
  and a non-zero exit if anything was skipped. Unresolvable EXTERNAL
  imports do not necessarily fail the run: a usage-surface pre-scan
  (`indexer/usage.py`) routes light usage to the websearch lane and
  queues an advisory reindex for heavy whole-library usage.
- **`websearch/`** — web knowledge for unresolvable external imports.
  When an imported package has no known or declared provider, the
  pipeline searches public documentation — one search plus a top-hit
  fetch per package, the digest injected into the summarize prompts —
  instead of describing blind, and every lookup failure degrades to a
  warning. The default backend chain is keyless (DuckDuckGo, Yahoo);
  keyed providers (Tavily, Brave, Google, Serper, SerpAPI, Brightdata)
  and a self-hosted SearXNG are opt-in via the `[websearch]` config
  section; `policy = "never"` restores the historical fail-fast.
  Findings are cached as a per-package side record, so re-indexes skip
  the network.
- **`query/`** — `SearchEngine` and `SourceFetcher`. The engine's pipeline:
  query rewrite (LLM, skippable) → hybrid recall per sub-query (FTS5 +
  embeddings, with LLM keyword smoothing) → reciprocal-rank fusion (k=60)
  → LLM rerank of the top pool, validated as a strict permutation of the
  candidates → agent-lean result dicts (no source text). The fetcher
  resolves a symbol's coordinates through user-declared source roots
  (`source_lookup_paths`): local text first, then a viewer URL
  (`#L5-L8` GitHub / `#L5-8` GitLab anchors), then `unavailable`.
  Multi-root ambiguity is governed by a match policy (`auto`,
  `first_match`, `ask`).
- **`service.py`** — the shared construction wiring used identically by the
  CLI and the MCP server: config discovery (`AI_LIBRARIAN_CONFIG` env var,
  explicit path, or defaults), store and gateway construction, and the
  `(SearchEngine, SourceFetcher)` query pair. One wiring, two surfaces,
  zero drift.
- **`mcp/`** — the stdio server. Exactly two tools mirroring the two-phase
  contract; lazy `mcp` import (it is an optional extra); logs to stderr
  only, so the stdio stream stays protocol-clean. Tool errors are
  protocol-level `isError` results, not crashes.
- **`cli.py`** — the `ai-librarian` entry point: `index`, `auto-index`,
  `search`, `fetch-source`, `mcp`. `--json` output is byte-identical to the
  MCP tool documents (both dump the same engine/fetcher dicts).

Data paths end to end:

```Text
Index time:  walk sources → parse (tree-sitter) → normalized_hash
             → install spec + summaries (LLM) → SQLite
             (skip+warn+tally on failures; tally decides the exit code)

Query time:  intent → rewrite (LLM, skippable) → hybrid recall (FTS5 + vec0)
             → RRF fusion → rerank (LLM, permutation-validated)
             → metadata cards (no source text)

Fetch:       symbol_id → coordinates → source roots
             → local text | viewer URL | unavailable
```

The `symbol_id` contract: `<qualified_name>` inside its package, prefixed
`::` for the package root, e.g. `mypkg.io.load_parquet` or `::main`.
C++ overloads that collide on the same coordinates are disambiguated
positionally — the first keeps the bare id, later ones gain `#2`, `#3`, … —
so call edges recorded at index time keep pointing at the right symbol
without rewriting.

Observability: logging is stderr-first (mandatory for MCP stdio), compact,
with extended levels (`SPAM`, `VERBOSE`, `DEBUG0..3`) and per-module level
overrides. Write-side failures follow skip+warn+tally; read-side (query)
refusals are user-input errors and get explicit exit codes `1`/`2`.

## Development

Repository layout:

```Text
src/ai_librarian/    the package (see Architecture above)
cpp/                 optional C++ acceleration modules (pybind11, CMake/CTest)
tests/python/        pytest suite (public API only)
docs/roadmap.md      what remains to be done (open verification items)
config.example.toml  every configuration knob, documented
```

The source of truth for how the system works is the code and this
README; [`docs/roadmap.md`](docs/roadmap.md) tracks what remains to be
done. Read both before changing architecture-level behavior.

House rules for contributions:

- Python is formatted with `yapf` (Google style, **2-space indent**, see
  `.style.yapf`); C++ with `clang-format` (Google style, see
  `.clang-format`).
- `ruff` must stay clean; lint-suppressing comments require an explicit
  justification, not a blanket `# noqa`.
- Tests exercise the **public API only** — no poking at `_`-prefixed
  internals — and assert on behavior, not private attributes.
- The [roadmap](docs/roadmap.md) tracks what remains to be done; design
  decisions are recorded in commit messages, not in code comments alone.

```Shell
# Check formatting (picks up the .style.yapf config in the repo root)
yapf --diff --recursive src tests

# Apply formatting in-place
yapf --in-place --recursive src tests

# Run linter
ruff check src tests

# Run the Python test suite
pytest tests/python/

# Build and run the C++ test suite
cmake -S . -B build && cmake --build build && ctest --test-dir build
```

## License

MIT License. See [LICENSE](LICENSE) for details.
