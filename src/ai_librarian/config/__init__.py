"""Multi-profile configuration package.

Precedence: CLI Flags > Environment Variables (`AI_LIBRARIAN_*`) >
TOML/YAML Config File > Built-in Defaults.

The built-in defaults themselves (the domain-prefixed constants —
`LLM_*`, `QUERY_*`, `INDEXER_*`, `EMBEDDING_*`, and `WS_*`) may be
overridden at import time by same-named environment variables (e.g.
`QUERY_RECALL_LIMIT=128`); they are the lowest-precedence layer, so
a config file or `AI_LIBRARIAN_*` mapping value still wins when set.

Environment variables carry the `AI_LIBRARIAN_` prefix and map to
lowercase dot-path keys by splitting on `__`. For example
`AI_LIBRARIAN_QUERY__RECALL_LIMIT=128` becomes `{"query": {"recall_limit": 128}}`.

Config file discovery order (first existing file wins):

  1. `path` argument (explicit `--config-file`)
  2. `AI_LIBRARIAN_CONFIG` environment variable
  3. `./config.yaml`, `~/.config/ai_librarian/config.yaml`,
     `~/.ai_librarian/config.yaml`, `/etc/ai_librarian/config.yaml`
  4. Built-in `DEFAULTS` (lowest precedence)

Both YAML (`.yaml`/`.yml`), JSON (`.json`, a subset of YAML read with
the same loader), and TOML (`.toml`, via `tomllib` or `tomli`) parse
into the same nested `dict` structure, so the rest of the config
layer never needs to know which format was read.

Why `load_config` returns a plain `Config` object rather than a raw dict:
the `Config` class wraps the dict and exposes typed attribute access
(`config.llm`, `config.indexer`, `config.websearch`, ...) plus strict
validation via `_materialize()`, so callers get `KeyError`-free,
type-checked configuration instead of `dict["a"]["b"]["c"]` guessing.
"""
