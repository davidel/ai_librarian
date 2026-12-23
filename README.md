# ai_librarian

<p align="center">
  <img src="https://raw.githubusercontent.com/davidel/ai_librarian/main/assets/LOGO.png" alt="AI_Librarian" width="600">
</p>

[![CI](https://github.com/davidel/ai_librarian/actions/workflows/ci.yml/badge.svg)](https://github.com/davidel/ai_librarian/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org)
[![PyPI version](https://img.shields.io/pypi/v/ai_librarian.svg)](https://pypi.org/project/ai_librarian/)

Give your AI coding agent a librarian: a durable, searchable index of
your private code, so it stops reinventing wheels that already exist
in your own libraries. Index your libraries once; your agent then
searches them in natural language and reads only the code it chose —
through the CLI or over MCP — with no database server required.

**At a glance:**

- Two tools your agent already knows how to use: `search_library`
  (ask in natural language) and `fetch_symbol_source` (read the code
  it picked) — via MCP or the same CLI commands.
- Index once, query forever: per-symbol summaries, full-text search,
  and vector embeddings in an embedded SQLite file by default, or a
  PostgreSQL server for shared deployments.
- Works with hosted LLM providers or entirely locally with Ollama —
  no API keys required for the local setup.
- Indexes Python, C++, JavaScript, TypeScript, Rust, SystemVerilog,
  Java, and Go.
- One config file drives everything: providers, models, trust roots,
  and where the index lives.

## The problem

LLMs know `numpy`, PyTorch, and the C++ standard library — that's in
their training data. They don't know your internal monorepo, your
in-house RPC client, or the weird log parser your team wrote three
years ago. Asked to work with proprietary code, the model guesses,
hallucinates an API, or writes a second, divergent implementation
that you now have to maintain.

Pasting raw files into the chat doesn't fix it. The agent still has
to read hundreds of files to find the one function it needs, and
the context window is too small to hold the whole monorepo anyway.

## The fix: search first, fetch second

ai_librarian indexes your libraries once — parsing every symbol,
writing a short summary of what each one does, and storing source
text, full-text search, and vector embeddings in an index store
(embedded SQLite by default, or a PostgreSQL server for shared or
multi-host deployments). Your agent then works in two steps:

1. **`search_library`** — ask in natural language ("parse a binary
   log record with a checksum"), get back ranked metadata cards:
   name, signature, summary, and where the symbol lives. No source
   text yet, so this step is cheap.
2. **`fetch_symbol_source`** — hand it the `symbol_id` of the winner
   and get the exact source the index stored at indexing time,
   plus how to import or include it. The window is spent only on
   code the agent actually chose to read.

The same two steps work from the command line, and through MCP
when your agent speaks it. By default the index is a single embedded
SQLite file — no database server, no daemon. For shared or multi-host
setups, point `index_store_uri` at a PostgreSQL server instead
(`postgres://user:pass@host:port/db`, or `postgres-embed:<data-dir>`
to have the CLI run and manage a local server itself).

**Contents:** [Quickstart](#quickstart) ·
[CLI reference](#cli-reference) · [Configuration](#configuration) ·
[Languages](#languages) · [What search and fetch return](#what-search-and-fetch-return) ·
[Private and external APIs](#private-and-external-apis) ·
[Keeping keys out of sandboxed environments](#keeping-keys-out-of-sandboxed-environments) ·
[C++ compilation flags](#c-compilation-flags) ·
[How it works under the hood](#how-it-works-under-the-hood) ·
[FAQ](#faq) · [Development install](#development-install) ·
[License](#license)

## Quickstart

### 1. Install

```shell
pip install 'ai-librarian[mcp,index]'
```

Without `[index]` you can search and serve an existing index, but
not build one; `[mcp]` adds the MCP server (step 4 below). Language
toolchains beyond Python are covered in [Languages](#languages).

### 2. Create a minimal config

Say your code lives under `~/code`. The config names your model
providers (the keys stay in environment variables — the config never
holds the key itself) and the local roots the indexer may read:

Option A — hosted provider:

```yaml
# ~/etc/ai_librarian.yaml
providers:
  openrouter:
    base_url: "https://openrouter.ai/api/v1"
    api_key_env: "OPENROUTER_API_KEY"
  openai:
    base_url: "https://api.openai.com/v1"
    api_key_env: "OPENAI_API_KEY"

llm:
  indexer_llm:
    model: "openrouter:some-good-chat-model"
    embedding:
      model: "openai:text-embedding-3-small"
      dimension: 1536
  query_llm:
    model: "openrouter:some-fast-chat-model"

# Local packages must live under an allowed root; the package id is
# the path relative to the root (e.g. local:mylib).
source_lookup_paths:
  - "~/code"
```

Two profiles do the work: `indexer_llm` writes the per-symbol
summaries at index time (pick a capable model; its writing is
what your agent reads later), and `query_llm` rewrites and
reranks searches (a fast model is plenty). See
[Configuration](#configuration) for the details, including model
stacks that fall back from a hosted provider to a local model.

Option B — fully local with Ollama, no API keys, no accounts,
no egress:

```shell
ollama pull qwen2.5-coder:14b
ollama pull llama3.1:8b
ollama pull nomic-embed-text
```

```yaml
# ~/etc/ai_librarian.yaml — note: no providers block needed.
llm:
  indexer_llm:
    model: "qwen2.5-coder:14b"
    embedding:
      model: "nomic-embed-text"
      dimension: 768
  query_llm:
    model: "llama3.1:8b"

source_lookup_paths:
  - "~/code"
```

A model string with no recognized provider prefix goes to the
built-in local endpoint (an OpenAI-compatible server on
`http://localhost:11434/v1` — Ollama out of the box) with no
credentials.

The CLI selects the config file with `--config-file` (YAML,
JSON, or TOML, detected by extension).
`AI_LIBRARIAN_CONFIG` points at the same file for the MCP server
(which takes no flags).

### 3. Index a library

```shell
ai-librarian --config-file ~/etc/ai_librarian.yaml index ~/code/mylib
```

That indexes one package. Language discovery is automatic — see
[Languages](#languages). First run is the slow part: every symbol
gets a summary and an embedding (minutes-to-hours scaled to package
size and hardware); a re-run only repairs the deferred. If
summarization or embedding fails for a symbol, that symbol is
deferred, the run continues, and structural records (names,
signatures) are always saved, so search keeps working with whatever
summaries exist. Exit codes: `0` success, `1` a hard failure, `2`
indexed but with deferred symbols to repair.

`auto-index` instead walks the package's external dependencies as it
resolves them and indexes those too, until it reaches a fixpoint or
the configured cap (`auto_index_max_packages`).

### 4. Search, then fetch

```shell
ai-librarian search "parse a binary log record with a checksum" --lang python
```

Output lines start with the `symbol_id` — copy that verbatim into
the next step:

```shell
ai-librarian fetch-source 'local:mylib|netlog.parse_record' --with-deps
```

A `symbol_id` is `{package_id}|{qualified_name}` — for example
`local:mylib|netlog.parse_record` above. The `|`
separator is the same for every language; inside the name,
Python uses `.` (`netlog.parse_record`), C++ and Rust use `::`
(`acme::engine::run`, `crate::util::greet::greeting` — Rust module
paths mirror the `mod` tree, `src/util.rs` is `crate::util` and
`src/util/mod.rs` is `crate::util` too), and JavaScript/TypeScript use
a `/` module path with `.` member separators (`lib/greet.formatGreeting`;
TypeScript additionally strips its extensions — `src/util.ts` is
`util`, `types/main.d.ts` is `types/main`).
C++ overloads that share a name get `#2`, `#3`, … suffixes.
Fetch prints the source stored in the index
(or reports it unavailable when no stored text covers the span),
plus the package block and interpretation described below.

Exit codes for search and fetch: `0` success (an empty search
prints `No matches`), `1` refused (unknown `symbol_id`, or a
search the engine rejects, e.g. against an empty index), `2`
invalid query. Add `--output PATH` to either command to write
the result to a file instead of stdout; the format is detected
from the extension (`.json`, `.yaml`/`.yml`, or `.txt` for the
human-readable listing above).

See [What search and fetch return](#what-search-and-fetch-return)
for the full shapes of both results, captured from a real index.

### 5. Let your agent use it (MCP)

```shell
pip install 'ai-librarian[mcp]'
ai-librarian-mcp   # stdio server; logs go to stderr, stdout is protocol
```

Register it with your MCP client, e.g.:

```json
{
  "mcpServers": {
    "ai_librarian": {
      "command": "ai-librarian-mcp",
      "env": { "AI_LIBRARIAN_CONFIG": "/home/you/etc/ai_librarian.yaml" }
    }
  }
}
```

The agent gets exactly two tools, mirroring the CLI:
`search_library(query, language, limit, rewrite, rerank)` and
`fetch_symbol_source(symbol_id, include_internal_deps)`.

## CLI reference

```
ai_librarian [--config-file FILE] [--config CFG_PATH=VALUE ...]
             [--log_level LEVEL] [--log_file FILE]
             [--log_mod_levels SPEC] COMMAND ...
```

### Global flags

| Flag | Description |
|---|---|
| `--config-file FILE` | Path to the config file (YAML, JSON, or TOML; default: built-in defaults — `AI_LIBRARIAN_CONFIG` is read only by the MCP entrypoint, see below) |
| `--config CFG_PATH=VALUE` | Override one config value (global flag, repeatable; parsed with `ast.literal_eval`; see [Overriding config values with `--config`](#overriding-config-values-with---config) for syntax and precedence) |
| `--log_level LEVEL` | Minimum log level for stderr and the log file |
| `--log_file FILE` | Also append the log to this file (same lines as stderr) |
| `--log_mod_levels SPEC` | Per-module log levels, comma-separated: `mod.name:level,...` |

### Subcommands

#### `index` / `auto-index`

```
ai_librarian index TARGETS... [--env-root DIR]
                   [--env-policy {never,manual,auto}]
                   [--env-build-policy {never,manual,auto}]
                   [--config CFG_PATH=VALUE ...]
```

Indexes one or more packages, given as local source paths or git
URLs. The `--env-*` flags are per-run overrides of the matching
`environment.*` config keys.

#### `search`

```
ai_librarian search QUERY --lang {cpp,go,java,js,python,rust,sv,ts}
                  [--limit N] [--no-rewrite] [--no-rerank]
                  [--output PATH] [--config CFG_PATH=VALUE ...]
```

Hybrid recall + LLM search over the indexed libraries. `--lang` is
mandatory. `--output` writes results to a file instead of stdout;
the format is detected from the extension: `.json`, `.yaml`/`.yml`,
or `.txt` (the human-readable listing).

#### `fetch-source`

```
ai_librarian fetch-source SYMBOL_ID [--with-deps]
                      [--output PATH] [--config CFG_PATH=VALUE ...]
```

Fetches the source for a symbol id (from search results): the text
stored in the index, or an explicit "unavailable" result when no
stored text covers the span. `--with-deps` attaches depth-1
cross-package internal deps.

#### `mcp`

```
ai_librarian mcp [--transport {stdio,http}] [--config CFG_PATH=VALUE ...]
```

Serves the MCP server (`search_library` + `fetch_symbol_source`).
`--transport` picks the transport for this run and overrides
`mcp.transport` from the config; the default is the config value,
itself defaulting to `stdio`. The server is otherwise configured via
the config file (pointed at by `AI_LIBRARIAN_CONFIG`, since MCP
clients do not let you pass arguments) or `--config`.

Transports:

- **stdio** (default) — one agent, one machine: the client launches
  the server as a child process; the server lives as long as that
  session.
- **http** (Streamable HTTP) — one resident server shared by several
  clients; see the `mcp.*` keys in
  [`config.example.yaml`](config.example.yaml). Binds
  `127.0.0.1` by default and has **no authentication**: do not expose
  it beyond localhost without an auth proxy in front.

### Overriding config values with `--config`

`--config` is a global flag, so it must come **before** the
subcommand, one override per flag (repeatable):
`ai_librarian --config A=1 --config B=2 COMMAND ...`.

`CFG_PATH` is a dot-separated path into the config tree:
`a.b.c=17` sets `cfg['a']['b']['c']`. If a key name contains a
literal dot, use a `/`-separated path instead (`llm/indexer_llm.model=...`).

`VALUE` is parsed with `ast.literal_eval`: numbers, booleans, `None`,
quoted strings, and containers become real values (`17`, `1.5`,
`true`, `"some-model"`, `[1,2]`, `{"a":1}`); anything that does not
parse falls back to the raw text, so plain words work unquoted
(`--config websearch.policy=fallback`).

The flag is repeatable and later specs win at shared keys.
Overriding a path that collides with an existing scalar (e.g.
`x=1 --config x.y=2`) is a config error.

In the resolution order (see [Configuration](#configuration)),
`--config` is the top-priority source: it beats `AI_LIBRARIAN_*` env
vars, the config file, and built-in defaults. `--config-file`, by
contrast, only picks *which* file is parsed.

## Configuration

### How settings are resolved

Every setting is resolved in this order — the first source that
sets a value wins:

| Priority | Source | Notes |
|---|---|---|
| 1 | CLI flags | `--config-file` picks the file; `--config` overrides individual values |
| 2 | `AI_LIBRARIAN_*` env vars | path into the config tree with `__` separators |
| 3 | The config file | YAML, JSON, or TOML (detected by extension) |
| 4 | Built-in defaults | live in `src/ai_librarian/config/defaults.py` |

Env vars replace `.`/nesting with `__`, so:

```shell
AI_LIBRARIAN_LLM__INDEXER_LLM__MODEL="openrouter:z-ai/glm-5.3-flash:floor"
AI_LIBRARIAN_SNAPSHOT_CACHE="false"
```

…are the same as writing `llm.indexer_llm.model` and
`snapshot_cache` in the file. This is how you configure the MCP
server, which takes no flags: put defaults in the file, override
per-deployment with env vars.

Two files are the documentation of record:

- **[`config.example.yaml`](config.example.yaml)** — every knob,
  annotated, with the reasoning for each default. Read it top to
  bottom once; it is written to be read.
- **[`src/ai_librarian/config/defaults.py`](src/ai_librarian/config/defaults.py)**
  — the executable source of truth for the defaults themselves.
  If the example file and the code ever disagree, the code wins.

One behavior worth knowing early: **unknown keys are rejected
loudly**. A typo in the config file fails at startup with a message
naming the offending key, instead of silently doing nothing.

### The knobs you are most likely to touch

The vast majority of setups only ever change a handful of settings.
Here they are, with the "why", and where to look for the rest.

#### `llm.indexer_llm.model` — the model stack

`model` accepts a comma-separated **stack**, tried left to right:

```yaml
llm:
  indexer_llm:
    model: "openrouter:z-ai/glm-5.3-flash:floor,llama3.1:8b"
```

The first entry is the primary; when it fails (rate limit, timeout,
5xx), it *cools off* and the next entry serves; after the cool-off
expires the primary is re-promoted. The `provider:` prefix routes
the entry through a named block in `providers:` (which supplies
`base_url` and `api_key_env`); entries without a prefix go to the
built-in local endpoint. Model strings — including OpenRouter-style
modifiers like `:floor` — are passed verbatim, never validated or
filtered locally. This stack syntax is what makes the
"hosted with local fallback" setup work.

Model strings carry a provider prefix (`openrouter:`, `openai:`,
`ollama:`) that must name a `[providers.*]` entry — that is where the
base URL and the API key environment variable come from (the config
never holds the key itself). A model string whose prefix matches no
declared provider is sent to the profile's default endpoint, a local
OpenAI-compatible server (`http://localhost:11434/v1`, i.e. Ollama
out of the box) with no credentials. There is no implicit fallback to
`OPENAI_API_KEY`: to reach OpenAI, declare the provider and use the
`openai:` prefix, as above.

#### `llm.query_llm` — why a second profile

Two profiles do two very different jobs:

- `indexer_llm` writes the per-symbol summaries at index time.
  Its writing is what your agent reads forever after — pick a
  *capable* model, accept the cost.
- `query_llm` rewrites and reranks search queries at serve time.
  It runs per-query, so *latency* dominates — a fast model is
  plenty, and if it fails, search degrades to plain retrieval
  rather than erroring.

Embeddings share the profile's chat model unless a profile gets its
own `embedding:` block. The dimension must match the embedder, and
**once a store exists its dimension and model are pinned** —
reopening it with different ones is refused, so decide the embedder
before the first real index.

#### `source_lookup_paths` — the trust roots

```yaml
source_lookup_paths:
  - "~/code"
```

Local packages must live under one of these roots, and the *package
id* is the path relative to the root (`~/code/mylib` becomes
`local:mylib`). This is simultaneously a security boundary (the
indexer will not read arbitrary filesystem paths) and the identity
scheme (moving a package between roots changes its id). If indexing
a repo fails with a path/lookup error, this is the first thing to
check.

#### `index_store_uri` — where the index lives

```yaml
# One of:
index_store_uri: "sqlite://~/.ai_librarian/index.db"   # default: one file, no server
index_store_uri: "postgres://user:pass@host:port/db"   # shared/external server
index_store_uri: "postgres-embed:<data-dir>"           # CLI-managed local server
```

The embedded SQLite default needs no daemon and is right for a
single developer. Switch to a real `postgres://` URI when several
machines (or your whole team's agents) should share one index, or
to `postgres-embed:` when you want PostgreSQL's behavior but not
the ops — the CLI then boots and manages a local server itself.

#### `indexer.compile_commands` — C/C++ compiler flags

```yaml
indexer:
  compile_commands: auto
```

C and C++ parsing needs real compiler flags. With `auto` (the
default), the indexer uses an explicit `compile_commands.json` path
if configured, else discovers one next to the package, else runs
the project's own build tool (cmake/meson/bazel) inside a scratch
directory to generate one, else falls back to heuristic flags.
Note that "auto" **may execute your project's build tool** — set
`compile_db_fallback_fatal: true` if a silent fallback to heuristics
is unacceptable, or `compile_commands: off` to never run builds.

#### Small but frequently useful

```yaml
auto_index_max_packages: 5    # cap for `auto-index` dependency walks
git_clone_hosts:              # allowlist; "*" allows any clone host
  - "*"
git_allow_file_targets: false # opt in to clone from file: URLs (trusted setups only)
snapshot_cache: true          # cache upstream package snapshots
```

`git_clone_hosts` deserves a second look: agents propose clone
targets at auto-index time, and the allowlist is what stops an
agent-invented URL from cloning from an arbitrary server.

Everything not covered above — rate limits, concurrency, websearch
backends, environment/install policies, parse-pool tuning — is
annotated in [`config.example.yaml`](config.example.yaml).

## Languages

Every package and symbol carries a canonical language key, and
searches can narrow on it (`--lang python`, `--lang cpp`, …). The
full set of keys is `cpp`, `go`, `java`, `js`, `python`, `rust`, `sv`,
`ts`.

Two things worth knowing up front:

- **Languages are discovered, not configured.** The indexer infers
  each package's language set from what it finds on disk — see
  step 3 of the [Quickstart](#quickstart). `--lang` only narrows the
  query; it never tells the indexer what language a file is.
- **Not every key has an adapter yet.** Today you can index Python,
  C++, JavaScript, TypeScript, Rust, SystemVerilog, Java, and Go.

How discovery works: each language adapter declares the manifest
files it recognizes (`pyproject.toml`, `setup.py`, `CMakeLists.txt`,
`conanfile.py`, …), and a manifest match wins outright; with no
recognizable manifest, a census of source-file extensions decides. A
package may carry several languages — a pybind11 kit indexes as
`python` and `cpp`, with the first one as primary — and every symbol
is tagged with its own language. If neither manifest nor extensions
are recognized (a pure-Go tree, say), indexing fails with a clear
error, since there is no adapter to parse it anyway.

System toolchains: for C/C++ indexing install
`sudo apt-get install -y gcc clang make cmake meson ninja-build`.
For Java indexing also install a JDK:
`sudo apt-get install -y openjdk-25-jdk-headless` (or any JDK ≥ 17;
only `javac`/`java` on PATH are used). The Go toolchain (`go`) and
Rust toolchain are picked up from PATH when present. The C++ adapter
additionally needs the `[index]` extra (libclang), which the
Quickstart's install command already includes.

What each adapter captures:

- **Python** (`.py`) — functions, classes, and methods, with imports
  and call edges resolved within the indexed tree. Parsing uses
  tree-sitter only; there is no stdlib `ast` fallback.
- **C++** (`.cc`, `.hh`, …) — libclang semantics via the `index`
  extra, with tree-sitter for structure. See the Quickstart's
  install step for the extra.
- **JavaScript** (`.js`, `.mjs`, `.cjs`, `.jsx`) — functions, classes,
  arrow functions, and top-level bindings, plus ESM and CommonJS
  imports (including `@scope/pkg` roots and Node builtins).
- **TypeScript** (`.ts`, `.tsx`, `.mts`, `.cts`) — everything the
  JavaScript adapter captures, plus interfaces, type aliases, enums
  (members as symbols), abstract classes, namespaces, ambient
  `declare` blocks, and tsconfig `paths`/`baseUrl` alias resolution.
  `.d.ts` files are indexed as declaration sources (no bodies), the
  same convention as C++ headers.
- **Rust** (`.rs`) — one lane per crate, keyed `rust:<crate name>`
  from `Cargo.toml`. Symbol paths follow the module tree (both 2015
  `mod.rs` and 2018-style layouts), `use` trees are flattened so
  `use a::b::{c, d as e}` yields one import root per leaf, and
  `crate::`/`super::`/`self::` paths are resolved to files. Trait
  impls record the trait in the signature with methods qualified as
  `Type::method`; `pub use` re-exports become import roots rather
  than duplicate symbols.
- **SystemVerilog** (`.sv`, `.svh`, `.v`, `.vh`) — modules,
  interfaces, packages, classes, tasks/functions, prototypes, DPI
  imports, and module instantiations, via the slang (pyslang)
  elaboration pass.
- **Java** (`.java`) — resolved call edges from a whole-package
  semantic pass (builtin `java.*`/`javax.*` runtime noise is
  dropped). Records are indexed as `struct`, enums as `class`,
  interfaces as `interface`, and constructors as `Owner.ownerShort`.
  Requires a JDK (`javac` on PATH).
- **Go** (`.go`) — functions, methods (qualified `Recv.Method` via the
  receiver's declaring type), and types (`struct{}`/`interface{}` as
  struct/interface, other declared types as class surfaces), with
  imports and call edges resolved by a whole-module `go/types`
  semantic pass; keyed from the `module` line of `go.mod`. Requires
  the Go toolchain on PATH.

<details>
<summary>Adapter internals (for the curious)</summary>

Rust aliases in use-trees are attribution-only and `self` collapses
to the parent module; wildcards root at the containing module, and
`mod m;` binds to `m.rs` or `m/mod.rs`. Java imports are grouped
under the `java` language key with the `static` keyword folded into
the spelling, and package declarations become import roots with
`"observed"` provenance. The Java pass runs in a spawned JVM child,
one batch per package.

</details>

## What search and fetch return

A worked example against `scripts/e2e/demo_repo` (the `pkglab`
fixture), captured from a real index. The same shapes come back
from the CLI (`search`/`fetch-source` with `--output`, format
detected from the file extension) and from the MCP tools
(`search_library`, `fetch_symbol_source`). The tools return
JSON on the wire; the payloads are rendered as YAML here, as
the same data, because the source reads better that way.

**1. Ask a natural-language question, get ranked candidates.**
Search never returns source text — it returns identity plus the
LLM-written summary, so an agent can pick what to read:

```shell
ai-librarian search "standard deviation of latency samples" --lang python --output search.yaml
# MCP: search_library(query="standard deviation of latency samples",
#                      language="python")
```

The full first hit (9 more follow, elided):

```yaml
- symbol_id: local:demo_repo|pkglab.stats.stddev
  qualified_name: pkglab.stats.stddev
  language: python
  kind: function
  signature: stddev(values, sample=True)
  summary: 'Computes standard deviation of numeric values, using sample (n-1) divisor
    by default or population (n) divisor; raises ValueError when fewer than two values
    are given. Returns: Float square root of squared deviations divided by the chosen
    divisor.'
  package_id: local:demo_repo
  package_name: demo_repo
```

Copy the top hit's `symbol_id` verbatim into step 2.

**2. Fetch the chosen symbol to read the real implementation.**
Beyond the source text, each fetch carries a `package` block
(identity, origin, import roots, provisioning, CMake link
targets, entry-point scripts) and an `interpretation` block (how
to import or include the symbol). The complete payload:

```shell
ai-librarian fetch-source 'local:demo_repo|pkglab.stats.stddev' --output fetch.yaml
# MCP: fetch_symbol_source(symbol_id="local:demo_repo|pkglab.stats.stddev")
```

```yaml
symbol_id: local:demo_repo|pkglab.stats.stddev
qualified_name: pkglab.stats.stddev
kind: function
signature: stddev(values, sample=True)
summary: 'Computes standard deviation of numeric values, using sample (n-1) divisor
  by default or population (n) divisor; raises ValueError when fewer than two values
  are given. Returns: Float square root of squared deviations divided by the chosen
  divisor.'
package_id: local:demo_repo
package_name: demo_repo
coordinates:
  relative_path: pkglab/stats.py
  start_line: 13
  end_line: 20
decl_coordinates: null
source_text: |
  def stddev(values, sample=True):
    """Standard deviation (sample by default, population otherwise)."""
    if len(values) < 2:
      raise ValueError("Stddev requires at least two values")
    center = mean(values)
    squared = sum((v - center)**2 for v in values)
    divisor = len(values) - 1 if sample else len(values)
    return math.sqrt(squared / divisor)
source_location: index
interpretation:
  kind: unknown
  snippet: null
  symbol_ref: null
  origin: unknown
package:
  package_id: local:demo_repo
  name: demo_repo
  version: c915196fe72ee8a10450f9d3d444a7ddf4e559de
  language: python
  origin_type: local
  repo_url: null
  repo_subpath: ''
  import_roots:
  - pkglab
  provisioning:
    method: custom
    verification: stripped
    derived_from: null
    prerequisites:
    - pip package 'demo_repo' is neither the project name None nor a declared dependency
    - consult README.md at the package root for authoritative installation instructions
  link: null
  invocation: null
```

Here `source_text` is sliced from the bytes stored in the index
(`source_location: "index"`), so it resolves even after the
original tree is moved or deleted. `interpretation` is honestly
`unknown` for this package shape (nothing could be derived);
when it can be derived it carries the import/include snippet
instead — see the origin vocabulary below.

With `--with-deps` (CLI) or `include_internal_deps` (MCP), a
fetch additionally carries an `internal_deps` list:
cross-package internal dependencies attached the same way, each
with its own package block. It is empty for the fetch above —
`stddev` calls `mean`, but that is the same package.

Fields like `provisioning.verification` and the various `origin`
fields use a small vocabulary: `manifest` (cross-checked against
a manifest), `derived` (computed from the tree layout),
`unverified` (model-proposed, treat as a hint), `unknown`
(nothing could be derived), and `stripped` (generation refused;
see `derived_from`). A `null` provisioning means no install spec
was generated; the derived facts still apply.

## Private and external APIs

Code rarely imports only what you wrote. When indexing meets an
import it cannot resolve locally, a websearch lane looks the API
up on the public web and folds a short digest into the summarize
prompts, so external symbols get honest context too. Lookups are
cached per package, so re-indexing does not repeat them.

The default policy is `fallback` (search only the APIs actually
used) with keyless backends (DuckDuckGo, Yahoo — they work out of
the box). To never do web I/O, set it in YAML:

```yaml
websearch:
  policy: "never"
```

Keyed backends (Tavily, Brave, Google, Serper, SerpAPI,
Brightdata) and self-hosted SearXNG are opt-in; see
`config.example.yaml`.

One caution, because it surprises people: until dependencies
are indexed (or websearch is off), summaries for symbols that
call unresolvable externals are necessarily weaker. `auto-index`
exists for exactly this reason.

## Keeping keys out of sandboxed environments

If your indexer or agent runs somewhere you don't fully trust,
use [`superproxy`](https://github.com/davidel/superproxy)
(PyPI: `superproxy`; `pip install "ai-librarian[superproxy]"`).
It holds the API keys (OpenRouter, OpenAI, Serper, Tavily, Brave)
and injects them into outbound requests, so keys never enter the
sandbox. Point providers and websearch backend URLs at it; see
`config.example.yaml`.

## C++ compilation flags

C/C++ parsing needs real compiler flags. ai_librarian looks for
a `compile_commands.json` (CMake, Meson, or Bazel) and, in
`auto` mode (the default), can generate one by running the
project's build tools in a scratch directory. The
`indexer.compile_commands` setting also accepts an explicit path
to a database, or `off` to skip generation and use heuristic
flags only.

<details>
<summary>Bazel setup (pinned tool versions)</summary>

For Bazel workspaces you additionally need `bazelisk` (provides
`bazel`) and the `bazel-compile-commands` converter:

```shell
sudo curl -fsSL -o /usr/local/bin/bazelisk \
  "https://github.com/bazelbuild/bazelisk/releases/download/v1.19.0/bazelisk-linux-amd64"
sudo chmod +x /usr/local/bin/bazelisk
wget https://github.com/kiron1/bazel-compile-commands/releases/download/bazel-compile-commands-v0.22.4/bazel-compile-commands_0.22.4-noble_amd64.deb
sudo apt-get install -y ./bazel-compile-commands_0.22.4-noble_amd64.deb
```

</details>

## How it works under the hood

You don't need this section to use ai_librarian, but it explains
the odd corners:

- **Index time:** source roots are walked, files parsed by their
  language adapter, imports classified (internal, known-external,
  unknown), summaries generated per symbol (bottom-up over the
  call graph), embeddings computed, everything written to the
  configured index store (SQLite or Postgres). Per-symbol failures are
  deferred, never fatal
  mid-run; the exit code reflects the final tally.
- **Query time:** optional LLM rewrite, hybrid recall (full-text
  plus vector), reciprocal-rank fusion, optional LLM rerank,
  metadata cards out. Every LLM stage degrades to plain
  retrieval if it fails.
- **Fetch:** symbol ID to coordinates to the stored file text,
  sliced to the definition span; `unavailable` when nothing
  stored covers it.
- **Observability:** logging goes to stderr (required for MCP
  stdio), with extended levels `SPAM`, `VERBOSE`, `DEBUG0..3`
  and per-module overrides via `--log_mod_levels`.

## FAQ

**Does my code or my queries leave my machine?**

Three different cases:

- *Indexing and searching local packages*: the packages are read
  from your disk; the only external traffic is to the LLM providers
  you declared, plus (by default, see below) websearch lookups of
  unresolved external APIs.
- *Declared providers*: chat and embedding models named with a
  `provider:` prefix are called at that provider's URL. With the
  fully local Ollama setup (Quickstart option B), nothing leaves
  your machine at all.
- *Websearch*: the default `fallback` policy looks unresolved
  external API names up on the public web with keyless backends.
  Set `websearch.policy: "never"` for zero web I/O.

**Can several machines share one index?**

Yes — point `index_store_uri` at a PostgreSQL server
(`postgres://...`), or use `postgres-embed:<data-dir>` to let the
CLI run and manage a local PostgreSQL server itself.

**When do I need to reindex?**

Re-running `index` or `auto-index` on your source roots repairs
symbols that were deferred in earlier runs and picks up source
changes. It is never required after every edit; the index is a
durable artifact, and search keeps working with whatever summaries
exist.

**Which MCP clients work?**

Any client that speaks MCP stdio (Claude Desktop, Cursor, and
similar). For a resident server shared by several clients, run
`ai-librarian mcp --transport http` — see the
[CLI reference](#cli-reference) for the security notes first.

**How do I upgrade an existing index?**

The pinned store config versions its format. If you open a store
built by an older format, the run refuses with a message telling
you to delete the index store and reindex — rather than mixing
incompatible symbol IDs or vectors. Re-running `index` or
`auto-index` on your source roots rebuilds it.

**Where are all the config options?**

[`config.example.yaml`](config.example.yaml) documents every knob
with the reasoning for each default, and
[`src/ai_librarian/config/defaults.py`](src/ai_librarian/config/defaults.py)
is the executable source of truth. See
[Configuration](#configuration) for the resolution order.

## Development install

From GitHub directly:

```shell
pip install 'ai-librarian[mcp,index] @ git+https://github.com/davidel/ai_librarian.git'
```

Or clone and install editable with the test tooling:

```shell
pip install -e '.[dev]'
yapf --diff --recursive src tests   # formatting (2-space, .style.yapf)
ruff check src tests                # lint
pytest tests/python/                # test suite
cmake -S . -B build && cmake --build build && ctest --test-dir build  # C++ (optional)
```

Project conventions: Google style, 2-space indent, `ruff` clean,
tests exercise the public API only (never `_`-prefixed
internals), and design rationale goes in commit messages, not
just code comments.

## License

MIT. See [LICENSE](https://github.com/davidel/ai_librarian/blob/main/LICENSE).
