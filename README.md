# ai_librarian

<p align="center">
  <img src="https://raw.githubusercontent.com/davidel/ai_librarian/main/assets/LOGO.png" alt="AI_Librarian" width="600">
</p>

[![CI](https://github.com/davidel/ai_librarian/actions/workflows/ci.yml/badge.svg)](https://github.com/davidel/ai_librarian/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![PyPI version](https://img.shields.io/pypi/v/ai_librarian.svg)](https://pypi.org/project/ai_librarian/)

Give your AI coding agent a librarian: a durable, searchable index of
your private code so it stops reinventing wheels that already exist.

## The problem

LLMs know `numpy`, PyTorch, and the C++ standard library — that's in
their training data. They don't know your internal monorepo, your
in-house RPC client, or the weird log parser your team wrote three
years ago. Asked to work with proprietary code, the model guesses,
hallucinates, or reinvents the utility badly. You end up with a second,
divergent implementation you now own.

Pasting raw files into the chat doesn't fix it. The agent still has to
read hundreds of files to discover that `yourpkg.io.load_parquet`
exists — and it pays that reading cost on every single task.

What the agent needs is pre-digested knowledge: built once, queried
cheaply, available forever.

## What ai_librarian does

ai_librarian builds a searchable index of your codebase. It reads your
repositories, parses every file, and records each symbol — functions,
classes, methods, their signatures, where they live, and what they
call. An LLM then writes a plain-English summary for each symbol so
your agent can understand what something does without reading the
source.

Later, your agent asks questions in natural language and gets back a
small handful of compact metadata cards — no walls of source code.
Search is hybrid (full-text plus vector embeddings) with optional
LLM-assisted rewriting and reranking. If the LLM is down or missing,
search still works — it just falls back to plain retrieval.

The agent gets two tools:

- **`search_library`** — ask in plain English, get back ranked
  metadata cards (symbol name, signature, summary, where it's defined).
  A few dozen tokens per candidate — enough to decide if it's relevant.
- **`fetch_symbol_source`** — give it a symbol ID, get the actual source
  code stored in the index at indexing time (the index serves itself
  wherever the file lives), or an explicit "unavailable." Your agent
  pays for source code only for the symbol it actually chooses.

Everything lives in a single SQLite file (with full-text search and
vector embeddings). No services to run, no infrastructure to manage.

## Install

```Shell
pip install ai-librarian
```

If you want the MCP server (to connect to an AI coding agent):

```Shell
pip install 'ai-librarian[mcp]'
```

If you want to build indexes (includes C/C++ parsing tooling):

```Shell
pip install 'ai-librarian[index]'
sudo apt-get install -y gcc clang make cmake meson ninja-build
```

C++ indexing requires the `index` extra: libclang is the only C++
parser, and a C++ package indexed without it fails with an install
hint rather than falling back to a degraded parse.

For Bazel workspaces you'll also need `bazelisk` (provides `bazel`)
and the `bazel-compile-commands` converter:

```Shell
# NOTE: pinned versions below match CI at time of writing; newer releases
# may require adjusting URLs/filenames.
sudo curl -fsSL -o /usr/local/bin/bazelisk \
  "https://github.com/bazelbuild/bazelisk/releases/download/v1.19.0/bazelisk-linux-amd64"
sudo chmod +x /usr/local/bin/bazelisk
sudo ln -sf /usr/local/bin/bazelisk /usr/local/bin/bazel

wget https://github.com/kiron1/bazel-compile-commands/releases/download/bazel-compile-commands-v0.22.4/bazel-compile-commands_0.22.4-noble_amd64.deb
sudo apt-get install -y ./bazel-compile-commands_0.22.4-noble_amd64.deb
```

For a development version straight from GitHub, replace the package
name with the git URL, e.g. `pip install 'ai-librarian @
git+https://github.com/davidel/ai_librarian.git'` (extras work the
same way: `'ai-librarian[mcp] @ git+https://…'`). Cloning the repo
and installing editable as below also gives you a development
install:

For a development install (everything plus test tooling):

```Shell
pip install -e '.[dev]'
```

## Configure

ai_librarian is configured with a YAML file. See
[`config.example.yaml`](https://github.com/davidel/ai_librarian/blob/main/config.example.yaml) for all the knobs with
comments. Setting precedence is: CLI flags, then `AI_LIBRARIAN_*`
environment variables, then the config file, then built-in defaults.

```Shell
export AI_LIBRARIAN_CONFIG=~/etc/ai_librarian.yaml
```

At minimum you'll want to point it at an LLM. The config defines
providers (OpenAI-compatible endpoints) and model profiles. Two profiles
are used:

- **`indexer_llm`** — for writing symbol summaries at index time. You
  want a strong model here (it writes the documentation your agent
  will rely on).
- **`query_llm`** — for rewriting and reranking searches at query time.
  A fast local model (like Ollama) is usually plenty.

Example snippet:

```yaml
providers:
  openrouter:
    base_url: "https://openrouter.ai/api/v1"
    api_key_env: "OPENROUTER_API_KEY"

llm:
  indexer_llm:
    model: "openrouter:z-ai/glm-5.3-flash:floor,llama3.1:8b"
    temperature: 0.2
    max_tokens: 4096
  query_llm:
    model: "llama3.1:8b"
    base_url: "http://localhost:11434/v1"
```

Models are specified as a comma-separated stack — entries are tried
left to right. If one fails it cools off and the primary is retried
later. So the example above tries OpenRouter first, falls back to a
local Ollama model if needed.

The index store lives at `index_store_uri` (default:
`~/.ai_librarian/index.db`) — a single SQLite file. Nothing else to
run.

## Index your code

Point ai_librarian at a library and let it build the index:

```Shell
ai-librarian auto-index ~/code/mylib
```

`auto-index` walks the package, parses everything, and — importantly —
follows external dependencies it discovers along the way, indexing
those too until it reaches a fixpoint (or a cap you set).

If you just want to index a single package without dependency
discovery:

```Shell
ai-librarian index ~/code/mylib
```

Indexing is resilient. If a symbol summary fails to generate, that
symbol is deferred and the run continues. Structural records (names,
signatures, call edges) are always saved, so full-text search keeps
working even if some LLM-authored summaries are missing. At the end
you get a tally of what succeeded and what was deferred.

### C++ compilation flags

For C/C++ code, ai_librarian needs real compiler flags to parse
accurately. It looks for a `compile_commands.json` (from CMake, Meson,
or Bazel) next to your package. If it can't find one, it can try to
generate one by running your project's build tools in a scratch
directory. You can control this with the `compile_commands` setting
in your config — `auto` (the default), a path to a specific database,
or `off` to skip compile-db generation and use heuristic flags only.

## Search

The index is multi-language: every package and symbol carries a
canonical language key (`cpp`, `go`, `java`, `js`, `python`, `rust`),
and every search must specify one. Once you have an index, search it
from the shell:

```Shell
ai-librarian search "parse a binary log record with a checksum" --lang cpp
ai-librarian search "read parquet with column pruning" --lang python --limit 5 --json
```

Results are metadata cards — symbol name, qualified name, language,
signature, summary, and where it's defined, all of the requested
language. No source text, so the results stay compact and cheap to
read.

Exit codes: `0` = success, `1` = refused (empty index or unknown
symbol), `2` = invalid query.

To fetch the actual source for a symbol you found:

```Shell
ai-librarian fetch-source mypkg.io.load_parquet --with-deps
```

Source text is stored in the index at indexing time, so a fetch
resolves from the index itself wherever the index file lives; when
no stored text covers the symbol it honestly reports `unavailable`.

## Connect to your AI coding agent

ai_librarian speaks MCP (Model Context Protocol) over stdio — the
transport every MCP client uses. Run the server:

```Shell
ai-librarian-mcp
```

Then register it with your client (example for Claude Code, Cursor,
etc.):

```JSON
{
  "mcpServers": {
    "ai_librarian": {
      "command": "ai-librarian-mcp",
      "env": { "AI_LIBRARIAN_CONFIG": "/home/you/etc/ai_librarian.yaml" }
    }
  }
}
```

The agent then gets two tools:

- `search_library(query, language, limit, rewrite, rerank)` — natural
  language search over your indexed code in one canonical language
  (`cpp`, `go`, `java`, `js`, `python`, `rust`); language is required.
- `fetch_symbol_source(symbol_id, include_internal_deps)` — get the
  source for a specific symbol.

Each fetch result also carries a `package` block describing how the
owning library is meant to be present: identity fields (`package_id`,
`name`, `version`, `language`, `origin_type`, `repo_url`,
`repo_subpath`, `import_roots`) plus `provisioning` — the indexed
install spec's `method`, `verification`, `derived_from`, and
`prerequisites` only (or `null` when no spec was generated). Treat
`provisioning` as a precondition to check, not a command to run: the
spec's install commands and import snippet are never exposed. Derived
facts ride alongside: `import_roots` (with `import_origin`), `link`
(CMake targets for C++ packages), and `invocation` (console scripts
for Python packages), each with its provenance (`derived`,
`manifest`, `unverified`, or `unknown`). Every result also carries an
`interpretation` — how to import or include the fetched symbol —
or an honest `unknown` when nothing can be derived. Internal-
dependency entries carry the same blocks for their own package.

A real `fetch_symbol_source` result for a Python symbol, reproduced
from a seeded live run. `source_text` is sliced from text stored in
the index, and `source_location` is `"index"` — or `"unavailable"`
with
`source_text: null` when no stored text covers the symbol:

```JSON
{
  "symbol_id": "local:retrykit::retry",
  "qualified_name": "retry",
  "kind": "function",
  "signature": "def retry(): ...",
  "summary": "does the thing",
  "package_id": "local:retrykit",
  "package_name": "retrykit",
  "coordinates": {
    "relative_path": "retry.py",
    "start_line": 1,
    "end_line": 3
  },
  "decl_coordinates": null,
  "source_text": "def retry(func=None, *, attempts=3):\n  \"\"\"Call func with retries.\"\"\"\n  return func()\n",
  "source_location": "index",
  "interpretation": {
    "kind": "import",
    "snippet": "import retry",
    "symbol_ref": "retry.retry",
    "origin": "derived"
  },
  "package": {
    "package_id": "local:retrykit",
    "name": "retrykit",
    "version": "1.2.0",
    "language": "python",
    "origin_type": "local",
    "repo_url": null,
    "repo_subpath": "",
    "import_roots": ["retry"],
    "provisioning": {
      "method": "pip",
      "verification": "manifest",
      "derived_from": "pyproject.toml",
      "prerequisites": ["Python 3.10+"]
    },
    "link": null,
    "invocation": {
      "scripts": {"retry-tool": "retry.cli:main"},
      "origin": "manifest",
      "derived_from": "pyproject.toml#[project.scripts]"
    }
  },
  "internal_deps": [
    {
      "symbol_id": "local:acmelib::run",
      "qualified_name": "run",
      "summary": "does the thing",
      "package_id": "local:acmelib",
      "package_name": "acmelib",
      "source_text": "int run();\ninline int helper() { return run(); }\n",
      "source_location": "index",
      "interpretation": {
        "kind": "include",
        "snippet": "#include <acme/engine.hpp>",
        "symbol_ref": "acme/engine.hpp",
        "origin": "derived"
      },
      "package": {
        "package_id": "local:acmelib",
        "name": "acmelib",
        "version": "2.0.0",
        "language": "cpp",
        "origin_type": "local",
        "repo_url": null,
        "repo_subpath": "",
        "import_roots": [],
        "provisioning": {
          "method": "cmake_fetchcontent",
          "verification": "manifest",
          "derived_from": "CMakeLists.txt",
          "prerequisites": ["C++17"]
        },
        "link": {
          "cmake": ["acme::engine"],
          "origin": "manifest",
          "derived_from": "CMakeLists.txt"
        },
        "invocation": null
      }
    }
  ]
}
```

The same fetch for a C++ symbol — note `interpretation.kind` is
`"include"`, `provisioning.method` is `"cmake_fetchcontent"`,
`link` carries the CMake targets, and `invocation` is `null`:

```JSON
{
  "symbol_id": "local:acmelib::run",
  "qualified_name": "run",
  "kind": "function",
  "signature": "int run()",
  "summary": "does the thing",
  "package_id": "local:acmelib",
  "package_name": "acmelib",
  "coordinates": {
    "relative_path": "include/acme/engine.hpp",
    "start_line": 1,
    "end_line": 2
  },
  "decl_coordinates": null,
  "source_text": "int run();\ninline int helper() { return run(); }\n",
  "source_location": "index",
  "interpretation": {
    "kind": "include",
    "snippet": "#include <acme/engine.hpp>",
    "symbol_ref": "acme/engine.hpp",
    "origin": "derived"
  },
  "package": {
    "package_id": "local:acmelib",
    "name": "acmelib",
    "version": "2.0.0",
    "language": "cpp",
    "origin_type": "local",
    "repo_url": null,
    "repo_subpath": "",
    "import_roots": [],
    "provisioning": {
      "method": "cmake_fetchcontent",
      "verification": "manifest",
      "derived_from": "CMakeLists.txt",
      "prerequisites": ["C++17"]
    },
    "link": {
      "cmake": ["acme::engine"],
      "origin": "manifest",
      "derived_from": "CMakeLists.txt"
    },
    "invocation": null
  }
}
```

Provenance vocabulary on `provisioning.verification`, `link.origin`,
`invocation.origin`, and `interpretation.origin`: `"manifest"` means
cross-checked against a manifest; `"derived"` means computed
deterministically from the tree layout (import roots, header
includes); `"unverified"` means a model proposal — treat as a hint;
`"unknown"` means nothing could be derived. `provisioning: null`
means no install spec was generated — the derived facts above still
apply. A `stripped` verification means generation was refused:
consult the manifest named in `derived_from`.

The MCP server logs to stderr only, so the stdio stream stays clean
for the protocol.

## Handling private or external APIs

When indexing finds imports it can't resolve locally (external
libraries, internal packages not yet indexed), ai_librarian has a
websearch lane. It looks up the unknown APIs on the public web and
injects what it finds into the summarize prompts, so the index knows
something about external symbols too.

By default it uses keyless search engines (DuckDuckGo, Yahoo), so it
works out of the box. You can opt in to keyed backends (Tavily, Brave,
Google, Serper, SerpAPI, Brightdata) or a self-hosted SearXNG instance
by adding them to the `backends` list and setting the corresponding
API key environment variables. All lookups are cached per package, so
re-indexing doesn't repeat the network calls.

If you'd rather never do web I/O, set `policy = "never"` in the
`[websearch]` config section.

## Keeping keys out of sandboxed environments

If your indexer or agent runs somewhere you don't fully trust, use
[`superproxy`](https://github.com/davidel/superproxy) (PyPI: `superproxy`; install
with `pip install "ai-librarian[superproxy]"` or just `pip install superproxy`). It's a small proxy
that holds the API keys (OpenRouter, OpenAI, Serper, Tavily, Brave)
and injects them into requests. The sandbox talks to the proxy; the
proxy talks to the providers. Keys never enter the sandbox.

## How it works under the hood

You don't need to read this to use ai_librarian, but it helps if
something behaves unexpectedly.

**Index time:** walk sources → parse with tree-sitter → compute a
content hash → write symbol records → generate summaries with the LLM
→ store in SQLite. Failures are skipped and tallied, never fatal
mid-run. The exit code reflects the final tally.

**Query time:** your question → optional LLM rewrite → hybrid recall
(full-text + vector search) → reciprocal rank fusion → optional LLM
rerank → metadata cards back to you. Every LLM stage degrades
gracefully to plain retrieval.

**Fetch:** symbol ID → file coordinates → text stored in the index →
`unavailable` when no stored text covers the symbol.

The `symbol_id` is the qualified name inside its package, prefixed
with `::` for package root — for example `mypkg.io.load_parquet` or
`::main`. C++ overloads that share coordinates get `#2`, `#3`, etc.
suffixes so call edges always point at the right symbol.

Observability: logging goes to stderr (required for MCP stdio) with
extended levels (`SPAM`, `VERBOSE`, `DEBUG0..3`) and per-module
overrides.

## Development

If you want to hack on ai_librarian itself:

- Python is formatted with `yapf` (Google style, 2-space indent — see
  `.style.yapf`). C/C++ uses `clang-format` (Google style).
- `ruff` must stay clean. Lint-suppressing comments need a reason — no
  blanket `# noqa`.
- Tests use only the public API, never `_`-prefixed internals.
- Design decisions live in commit messages, not just code comments.

```Shell
yapf --diff --recursive src tests   # check formatting
ruff check src tests                # lint
pytest tests/python/                # Python test suite
```

For C++ tooling (optional):

```Shell
cmake -S . -B build && cmake --build build && ctest --test-dir build
```

The code and this README are the source of truth for how the system
works. Remaining work is tracked in [`docs/roadmap.md`](https://github.com/davidel/ai_librarian/blob/main/docs/roadmap.md).

## License

MIT. See [LICENSE](https://github.com/davidel/ai_librarian/blob/main/LICENSE).
