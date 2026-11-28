# ai_librarian

[![CI](https://github.com/davidel/ai_librarian/actions/workflows/ci.yml/badge.svg)](https://github.com/davidel/ai_librarian/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

A two-phase library discovery index for AI coding agents: `search_library`
finds matching symbols through hybrid (BM25 + vector) retrieval over
LLM-generated summaries, and `fetch_symbol_source` returns the verified
source for the matched symbol, with imports and install instructions. The
goal is to make agents reuse the internals of indexed libraries instead of
rewriting the same functionality over and over.

## Features

- **Two-phase discovery** — `search_library` + `fetch_symbol_source`, exposed
as MCP tools, with portable (checkout-agnostic) source coordinates.
- **Storage** — a KV-shaped `IndexStore` seam over a SQLite v1 backend:
FTS5 (porter) BM25 ranking, `sqlite-vec` nearest-neighbor search, and
one-transaction symbol upserts so a crash can never leave a symbol
half-searchable.
- **LLM gateway** — any OpenAI-compatible endpoint (Ollama, llama.cpp,
OpenRouter, ...), comma-separated model stacks tried left-to-right with
cool-off and primary re-promotion, per-endpoint rate limiting, and
structured-JSON enforcement with corrective retries.
- **Configuration** — hierarchical load (defaults < TOML/YAML < `AI_LIBRARIAN_*`
env < CLI flags), a provider registry, and verbatim model strings (provider
modifiers like `:floor` are never validated locally).
- **Data contracts** — validated, keyword-constructible records
(`InstallSpec`, `PackageRecord`, `SourceCoordinate`, `SymbolMetadata`) with
explicit `to_dict()` / `from_dict()` serialization.
- **Observability** — compact logging with extended levels
(*SPAM*, *VERBOSE*, *DEBUG0..3*), stderr-first so MCP stdio stays clean, and a
skip+warn+tally failure policy for indexing runs.
- **C++ acceleration** — optional pybind11-based modules (AST/graph hot
paths), wired into CMake/CTest from day one.

## Install

From the *Github* repository:

```Shell
$ pip install git+https://github.com/davidel/ai_librarian.git
```

Or, for development (tests, linter, formatter included):

```Shell
$ pip install -e '.[dev]'
```

## Quick start

Index a symbol into a local SQLite index and search it:

```Python
from ai_librarian.models import SourceCoordinate, SymbolMetadata
from ai_librarian.storage.base import open_index_store

store = open_index_store("sqlite://~/.ai_librarian/index.db")
symbol = SymbolMetadata(
    symbol_id="demo::spatial.mahalanobis",
    package_id="demo",
    kind="function",
    qualified_name="spatial.mahalanobis",
    signature="def mahalanobis(u, v, vi): ...",
    summary="Computes the Mahalanobis distance between two vectors.",
    coordinates=SourceCoordinate(
        package_id="demo", version="1.0",
        relative_path="spatial/distance.py",
        start_line=10, end_line=25, ast_hash="abc123"),
    parameters_desc={"u": "first vector", "v": "second vector"})
store.upsert_symbol(symbol, embedding=[0.1] * 768)

hits = store.search_text("mahalanobis distance")       # BM25 (FTS5)
hits = store.search_vector([0.1] * 768)                # nearest neighbor
record = store.get_symbol("demo::spatial.mahalanobis")  # full record
```

Describe an LLM stack in `config.toml` — hosted model first, local fallback:

```TOML
[providers.openrouter]
base_url = "https://openrouter.ai/api/v1"
api_key_env = "OPENROUTER_API_KEY"

[llm.indexer_llm]
model = "openrouter:z-ai/glm-5.3-flash:floor,llama3.1:8b"
temperature = 0.2
max_tokens = 4096
```

```Python
from ai_librarian.config import load_config
from ai_librarian.llm.gateway import LLMGateway

profile = load_config(path="config.toml").llm_profile("indexer_llm")
gateway = LLMGateway(profile)
answer = gateway.chat_json("list the supported install methods",
                           schema_hint='{"methods": ["pip", "apt", ...]}')
```

## Logging

Logging follows the *py_misc_utils* `alog` conventions: the compact
`LEVELYYMMDD HH:MM:SS.ffffff;PID;MODULE[;EXTRA...]` header (one per
message line), the extended levels *SPAM*, *VERBOSE* and *DEBUG0..3*
(numeric values 8, 9, 11..14, placed around `DEBUG=10`), and setup via
`log_level`, `log_file`, `log_mod_levels` and `log_emit_extra` (output
defaults to *STDERR*, so MCP stdio stays clean):

```Python
from ai_librarian.logging_setup import setup_logging

setup_logging(log_level="debug1", log_mod_levels="ai_librarian.indexer:spam",
              log_emit_extra=["funcName"])
```

```Shell
D120261128 14:19:59.070486;2957;indexer: indexed 42 symbols
D120261128 14:19:59.070486;2957;indexer: package demo
IN20261128 14:19:59.071102;2957;query: served search_library in 12ms
```

## Documentation

The architectural and implementation plan
([docs/ai_librarian_implementation_plan.md](docs/ai_librarian_implementation_plan.md))
covers the system architecture, data contracts, and component specs.

## Development

The codebase adheres to **Google Python Style** with **2-space indentation**,
formatted using `yapf` with the repository `.style.yapf` configuration file,
and linted with `ruff`. C++ code follows the **Google C++ Style Guide** via
`.clang-format`, built with CMake and tested with CTest/GoogleTest.

API privacy: leading-underscore (`_` prefixed) modules, classes, members, and
functions are internal implementation details. Tests must never poke into
them, and neither should any other code outside the module owning them.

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
