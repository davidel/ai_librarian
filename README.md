# ai_librarian

[![CI](https://github.com/davidel/ai_librarian/actions/workflows/ci.yml/badge.svg)](https://github.com/davidel/ai_librarian/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

Give your AI coding agent a librarian: a durable, searchable index of
your private code, so it stops reinventing utilities that already
exist.

## Why

LLMs know `numpy`, PyTorch, C++ `std` — that's in the training data.
They don't know your internal monorepo or your in-house RPC client.
Asked to parse a proprietary log format, the model reinvents the
utility, badly, and you own a divergent second implementation.

Pasting raw files into the context doesn't fix it. The agent would
still have to read hundreds of files to learn that
`yourpkg.io.load_parquet` exists, and it pays for that reading on
every task. What the agent needs is pre-digested knowledge: built
once, queried cheaply, forever.

## What it does

**Index time:** walk the repository, parse every file with tree-sitter,
and record one durable entry per symbol: qualified name, signature,
line coordinates, resolved call dependencies. On top of that skeleton
an LLM writes a one-line summary, a description and domain keywords
per symbol. Everything load-bearing (content hashes, symbol ids,
invalidation rules) is deterministic; only the prose is LLM-authored,
and a content hash decides whether it gets regenerated.

**Query time:** the agent asks in natural language and gets back a
handful of compact metadata cards, no source text. Retrieval is
hybrid, full-text plus embeddings, with LLM-assisted query rewriting
and reranking; every LLM stage degrades to plain retrieval if the LLM
is absent or failing.

The agent-facing contract is two tools:

- `search_library` — natural language in, metadata cards out. A few
  dozen tokens per candidate; enough to decide relevance.
- `fetch_symbol_source` — one `symbol_id` in, one symbol's source out:
  local file text when a source root is configured, otherwise a
  GitHub/GitLab viewer URL, otherwise an explicit `unavailable`. The
  agent pays for source code only for the symbol it chose.

Ships as a Python library, a CLI, and an MCP server (stdio) exposing
those two tools. Storage is one SQLite file (FTS5, vectors, symbol
graph); no services to run.

### Status

Pre-1.0. Indexing (including `auto-index` with dependency-package
discovery and the websearch lane for unresolvable imports), the query
pipeline, source fetching, the MCP server and the CLI all work and are
covered by CI on every push. What remains is tracked in the
[roadmap](docs/roadmap.md). C++ acceleration exists only if profiling
ever shows the Python path is too slow (tree-sitter and sqlite-vec
already run in compiled C underneath).

## Using it

> The CLI is still stabilizing; a proper example-driven usage guide
> will land once it does.

```Shell
# Serving mode (read/query the index, MCP server):
pip install git+https://github.com/davidel/ai_librarian.git
# MCP server support:
pip install 'ai-librarian[mcp] @ git+https://github.com/davidel/ai_librarian.git'
# Indexing setup (building indexes, incl. real C/C++ flags): pip
# carries the python-ish tooling; system-natured tools follow the
# OS package path (pyproject.toml cannot name apt packages):
pip install 'ai-librarian[index] @ git+https://github.com/davidel/ai_librarian.git'
sudo apt-get install -y gcc clang make cmake meson ninja
# Bazel workspaces additionally need bazelisk (→ bazel) plus the
# bazel-compile-commands converter; see docs/USE_COMPILE_COMMANDS.md.
# Development install (everything above + test tooling):
pip install -e '.[dev]'
```

Point it at an LLM with a config file (YAML), see
[`config.example.yaml`](config.example.yaml) for the knobs. Precedence:
CLI flags, then `AI_LIBRARIAN_*` env vars, then the file, then
defaults.

```Shell
export AI_LIBRARIAN_CONFIG=~/etc/ai_librarian.toml
ai-librarian auto-index ~/code/mylib
```

Search from the shell:

```Shell
ai-librarian search "parse a binary log record with a checksum"
ai-librarian search "read parquet with column pruning" --limit 5 --json
ai-librarian fetch-source mypkg.io.load_parquet --with-deps
```

Exit codes for query commands: `0` success, `1` refused (empty index
or unknown `symbol_id`), `2` invalid query. `--json` prints the same
documents the MCP tools return, so the two surfaces cannot drift.

To expose it to a coding agent, run the MCP server (`ai-librarian-mcp`;
stdio, same config, logs to stderr) and register it with your client:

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

The agent then gets `search_library(query, limit, rewrite, rerank)`
and `fetch_symbol_source(symbol_id, include_internal_deps)`, the same
knobs as the CLI subcommands.

## Architecture

All components live under `src/ai_librarian/`.

`parsing/` holds the tree-sitter adapters. Each extracts symbols
(qualified names, signatures, line ranges), resolved calls and
imports, and computes the `normalized_hash`: a hash over a
serialization with comments, whitespace and docstrings stripped.
Reformatting a file never invalidates the index; a semantic edit
always does.

`storage/` is SQLite via `open_index_store()`: packages and symbols
(coordinates plus `normalized_hash`), the dependency graph, FTS5
full-text over summaries/keywords/signatures, and a `vec0` vector
table. A package is `<protocol>:<relative_path>`; a symbol is anchored
to its `(package, file, line range)`. `:memory:` mode exists for
tests.

`llm/` is the gateway. One OpenAI-compatible profile serves every
stage. A model stack is tried in order on transport failure, with
per-entry cool-off and automatic re-promotion of the primary once it
recovers; a token bucket spaces calls; `chat_json` retries malformed
JSON with the validator's complaint fed back. At query time a missing
or failing LLM degrades to plain retrieval rather than an error.

`indexer/` is the `IndexPipeline`: walk, stamp, parse, hash, then
install specs and per-symbol summaries through the gateway, persisting
as it goes. Failures are counted and skipped, never raised mid-run;
the run's exit code reflects the tally. An unresolvable external
import does not necessarily fail the run anymore: a usage pre-scan
(`indexer/usage.py`) sends light usage to the websearch lane and
queues an advisory reindex for whole-library usage.

`websearch/` describes unresolvable imports from public docs. One
search plus a top-hit fetch per package, the digest injected into the
summarize prompts; every lookup failure degrades to a warning. The
default backend chain is keyless (DuckDuckGo, Yahoo); Tavily, Brave,
Google, Serper, SerpAPI, Brightdata and a self-hosted SearXNG are
opt-in through the `[websearch]` config section, and `policy =
"never"` restores the old fail-fast. Findings are cached as a
per-package side record, so re-indexes skip the network.

`query/` is `SearchEngine` and `SourceFetcher`. The engine rewrites
the query (LLM, skippable), recalls per sub-query from FTS5 and the
vector table with LLM keyword smoothing, fuses with reciprocal rank
(k=60), and reranks the top pool, validating that the result is a
strict permutation of the candidates. Results carry metadata only.
The fetcher maps a symbol's coordinates through user-declared
`source_lookup_paths` to local text, a viewer URL (`#L5-L8` GitHub,
`#L5-8` GitLab anchors) or `unavailable`; multi-root ambiguity follows
the match policy (`auto`, `first_match`, `ask`).

`service.py` is the wiring shared by the CLI and the MCP server:
config discovery, store and gateway construction, the query pair. One
wiring for both surfaces.

`mcp/` is the stdio server exposing exactly the two tools; the `mcp`
package is an optional extra, imported lazily. Logs go to stderr only,
so the stdio stream stays protocol-clean, and tool errors come back
as tool errors rather than crashes.

`cli.py` is the `ai-librarian` entry point: `index`, `auto-index`,
`search`, `fetch-source`, `mcp`.

`tools/superproxy/` is a small proxy, separate from the package, that
holds the API keys for OpenRouter, OpenAI, Serper, Tavily and Brave
and injects them into requests. Use it when the indexer or an agent
runs somewhere you don't fully trust: the sandbox talks to the proxy,
the proxy talks to the providers, and the keys never enter the
sandbox. See [tools/superproxy/README.md](tools/superproxy/README.md).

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

The `symbol_id` contract: `<qualified_name>` inside its package,
prefixed `::` for the package root, e.g. `mypkg.io.load_parquet` or
`::main`. C++ overloads that collide on the same coordinates are
disambiguated positionally (the first keeps the bare id, later ones
gain `#2`, `#3`, ...), so call edges recorded at index time keep
pointing at the right symbol without rewriting.

Observability: logging is stderr-first (mandatory for MCP stdio) with
extended levels (`SPAM`, `VERBOSE`, `DEBUG0..3`) and per-module
overrides. Write-side failures follow skip+warn+tally; read-side
refusals are user-input errors with explicit exit codes `1`/`2`.

## Development

The code and this README are the source of truth for how the system
works; [`docs/roadmap.md`](docs/roadmap.md) tracks what remains to be
done.

House rules:

- Python is formatted with `yapf` (Google style, 2-space indent, see
  `.style.yapf`), C++ with `clang-format` (Google style).
- `ruff` stays clean; lint-suppressing comments need a justification,
  not a blanket `# noqa`.
- Tests exercise the public API only, no `_`-prefixed internals.
- Design decisions are recorded in commit messages, not in code
  comments alone.

```Shell
yapf --diff --recursive src tests      # check formatting
ruff check src tests                   # lint
pytest tests/python/                   # Python suite
cmake -S . -B build && cmake --build build && ctest --test-dir build
```

## License

MIT. See [LICENSE](LICENSE).
