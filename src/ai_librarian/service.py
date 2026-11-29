"""Shared service construction for the CLI and the MCP server.

Both entrypoints need the same three pieces — a resolved `Config`
(discovered from the standard locations or `--config`), an open
`IndexStore` sized by the indexer profile's embedding dimension, and an
`LLMGateway` — plus, for query paths, a `(SearchEngine, SourceFetcher)`
pair built from the configured source roots and symbol-lookup policy.
Keeping the construction here means the wiring exists exactly once; the
CLI's own helpers are thin aliases for backwards compatibility.
"""

import os

from ai_librarian.config import load_config
from ai_librarian.llm.gateway import LLMGateway

_CONFIG_ENV_VAR = "AI_LIBRARIAN_CONFIG"


def discover_config(environ=None):
  """Resolve the Config for entrypoints without CLI flags (the MCP server).

  Loads `load_config` with the process environment and an empty override
  map. Because `load_config` selects a file only via an explicit `path`,
  the `AI_LIBRARIAN_CONFIG` environment variable (a reserved name in the
  config module) points at the TOML/YAML file when one exists; without
  it the built-in defaults apply. The CLI keeps flag handling and passes
  the explicit `--config` path to `load_config` itself.
  """
  environ = os.environ if environ is None else environ
  path = environ.get(_CONFIG_ENV_VAR) or None
  return load_config(path=path, environ=environ, overrides={})


def open_store(config):
  """Open the index store with the profile's embedding dimension.

  The vec0 table width must match the transports' output; the profile
  dimension is the configured truth the pipeline probe enforces.
  """
  from ai_librarian.storage.base import open_index_store
  try:
    dimension = config.llm_profile("indexer_llm").embedding_dimension
  except Exception:  # no indexer profile configured: store-only use
    dimension = None
  return open_index_store(config.index_store_uri, embedding_dimension=dimension)


def open_gateway(config):
  """Build the query gateway from the indexer profile.

  Phase 3 wired the single shared profile for all stages; query paths
  reuse it so the gateway's transports and rate limits match what the
  indexer exercised.
  """
  return LLMGateway(config.llm_profile("indexer_llm"))


def query_services(config, store, gateway):
  """Build the `(SearchEngine, SourceFetcher)` query pair.

  `source_lookup_paths` feed the fetcher's local-text tier; the symbol
  policy from `[lookup_paths]` governs ambiguous path resolution. The
  engine is constructed with the gateway so rewrite/rerank can degrade
  when the LLM is missing or failing.
  """
  from ai_librarian.query.engine import SearchEngine
  from ai_librarian.query.fetcher import SourceFetcher
  engine = SearchEngine(store, gateway=gateway)
  fetcher = SourceFetcher(
      store,
      source_roots=config.source_lookup_paths,
      match_policy=config.lookup_paths["symbol"],
  )
  return engine, fetcher
