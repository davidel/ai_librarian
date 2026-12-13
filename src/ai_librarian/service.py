"""Shared service construction for the CLI and the MCP server.

Both entrypoints need the same three pieces — a resolved `Config`
(discovered from the standard locations or `--config-file`), an open
`IndexStore` sized by the indexer profile's embedding dimension, and an
`LLMGateway` — plus, for query paths, a `(SearchEngine, SourceFetcher)`
pair built from the configured source roots and symbol-lookup policy.
Keeping the construction here means the wiring exists exactly once; the
CLI's own helpers are thin aliases for backwards compatibility.

The service triangle is the single point where all run-level objects
are born:

  load_config(...)        -> Config   (CLI overrides > env > YAML > defaults)
  open_store(config)      -> IndexStore (SQLite KV + FTS5 + vec0;
                                         opened once per process,
                                         sized by [indexer].embedding_dim)
  open_gateway(config)    -> LLMGateway (rate limiter + model stack)
  websearch_services(...) -> (WebSearch, fetch) shared transport pool

Why one place: if the MCP server and the CLI each constructed their own
services, they'd each open a separate SQLite connection (WAL contention),
each spawn their own parse worker pool (libclang boot ~1s each), and
each reset the LLM rate limiter. Here they share nothing at runtime
(each process has its own), but the *shape* of construction is identical
so behavior is predictable across entrypoints.

Config discovery order:

  1. `path` argument (explicit --config-file)
  2. `AI_LIBRARIAN_CONFIG` env var
  3. `./config.yaml`, `~/.config/ai_librarian/config.yaml`,
     `~/.ai_librarian/config.yaml`, `/etc/ai_librarian/config.yaml`
     (first existing file wins)
  4. Built-in DEFAULTS (lowest precedence)

The store is sized by the indexer profile's embedding dimension because
the vec0 table is created with that fixed width — switching models
mid-index would corrupt vectors, so the dimension is probed once at
open time and enforced for the store's lifetime.
"""

import os

from ai_librarian.config.loader import load_config
from ai_librarian.llm.gateway import LLMGateway
from ai_librarian.websearch.fetch import fetch_url
from ai_librarian.websearch.http import RequestsHttp
from ai_librarian.websearch.search import (
    BraveSearch,
    BrightDataSearch,
    DuckDuckGoSearch,
    GoogleCustomSearch,
    SearxngSearch,
    SerpApiSearch,
    SerperSearch,
    TavilySearch,
    WebSearch,
    YahooSearch,
)

_CONFIG_ENV_VAR = "AI_LIBRARIAN_CONFIG"


def discover_config(environ=None):
  """Resolve the Config for entrypoints without CLI flags (the MCP server).

  Loads `load_config` with the process environment and an empty override
  map. Because `load_config` selects a file only via an explicit `path`,
  the `AI_LIBRARIAN_CONFIG` environment variable (a reserved name in the
  config module) points at the TOML/YAML file when one exists; without
  it the built-in defaults apply. The CLI keeps flag handling and passes
  the explicit `--config-file` path to `load_config` itself.
  """
  environ = os.environ if environ is None else environ
  path = environ.get(_CONFIG_ENV_VAR) or None
  return load_config(path=path, environ=environ, overrides={})


def open_store(config):
  """Open the index store with the profile's embedding facts.

  The vec0 table width must match the transports' output, and the
  model must match whatever built the stored vectors; both are pinned
  in the store's config record and verified at open (a mismatch fails
  loud instead of mixing incompatible vectors). The effective model
  is the embedding lane's head, or the chat model when the profile
  shares one model across chat and embeddings.
  """
  from ai_librarian.storage.base import open_index_store
  try:
    profile = config.llm_profile("indexer_llm")
    dimension = profile.embedding_dimension
    model = profile.embedding_model or profile.model
  except Exception:  # no indexer profile configured: store-only use
    dimension = None
    model = None
  return open_index_store(config.index_store_uri,
                          embedding_dimension=dimension,
                          embedding_model=model)


def open_gateway(config):
  """Build the query gateway from the indexer profile.

  Phase 3 wired the single shared profile for all stages; query paths
  reuse it so the gateway's transports and rate limits match what the
  indexer exercised.
  """
  profile = config.llm_profile("indexer_llm")
  return LLMGateway(profile,
                    json_retry_rounds=profile.json_retry_rounds,
                    max_tool_rounds=profile.max_tool_rounds)


def query_services(config, store, gateway):
  """Build the `(SearchEngine, SourceFetcher)` query pair.

  The fetcher reads source text stored in the index itself. The
  engine is constructed with the gateway so rewrite/rerank can degrade
  when the LLM is missing or failing.
  """
  from ai_librarian.query.engine import SearchEngine
  from ai_librarian.query.fetcher import SourceFetcher
  engine = SearchEngine(store,
                        gateway=gateway,
                        fetch_k=config.query["recall_limit"],
                        rerank_pool=config.query["rerank_pool"])
  fetcher = SourceFetcher(store)
  return engine, fetcher


def websearch_services(config):
  """Build the indexing-time websearch toolset from config (6.6).

  Returns `(None, None)` when `websearch.policy == "never"` — callers
  treat that exactly like today's fail-fast path. Otherwise constructs
  the configured backend chain over one shared `RequestsHttp` transport
  and binds `fetch_url` to the configured character budget; the pair
  `(WebSearch, fetch_closure)` is what the pipeline's websearch lane
  consumes. All validation (policy value, backend names, key presence,
  SearXNG URL) happens at `load_config` materialization time; this
  constructor is pure assembly.
  """
  settings = config.websearch
  if settings["policy"] == "never":
    return None, None
  http = RequestsHttp(timeout_s=settings["timeout_s"])
  keys = settings["backend_keys"]
  # Endpoint overrides from [websearch].backend_urls: keyed backends
  # can be pointed at an auth-injecting proxy (the superproxy package) or a
  # private mirror instead of their vendor URL. Keyless backends and
  # SearXNG already carry their URL through config or have none.
  urls = settings.get("backend_urls", {})
  constructors = {
      "tavily":
          lambda: TavilySearch(http, keys["tavily"], endpoint=urls.get("tavily")),
      "brave":
          lambda: BraveSearch(http, keys["brave"], endpoint=urls.get("brave")),
      "google":
          lambda: GoogleCustomSearch(
              http, keys["google"], keys["google_cse_id"], endpoint=urls.get("google")),
      "serper":
          lambda: SerperSearch(http, keys["serper"], endpoint=urls.get("serper")),
      "serpapi":
          lambda: SerpApiSearch(http, keys["serpapi"], endpoint=urls.get("serpapi")),
      "brightdata":
          lambda: BrightDataSearch(http,
                                   keys["brightdata"],
                                   settings["brightdata_zone"],
                                   endpoint=urls.get("brightdata")),
      "searxng":
          lambda: SearxngSearch(http, settings["searxng_url"]),
      "duckduckgo":
          lambda: DuckDuckGoSearch(http),
      "yahoo":
          lambda: YahooSearch(http),
  }
  backends = [constructors[name]() for name in settings["backends"]]
  searcher = WebSearch(backends)
  max_chars = settings["fetch_max_chars"]

  def fetch(url):
    """Fetch and extract text from `url` through the SSRF guard.

    Returns the extracted plain text, or raises FetchError on any
    acquisition/extraction failure.
    """
    return fetch_url(http, url, max_chars=max_chars)

  return searcher, fetch
