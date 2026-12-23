"""Import-time defaults: env-resolved constants and the DEFAULTS tree."""

from ai_librarian.config.env import env_value

# Built-in defaults. Each may be overridden at import time by a
# same-named environment variable (e.g. QUERY_RECALL_LIMIT=128) —
# the lowest precedence layer, below the config file and the
# `AI_LIBRARIAN_*` env mapping, so a config value still wins when set.
LLM_BASE_URL = env_value("LLM_BASE_URL", str, "http://localhost:11434/v1")
LLM_MODEL = env_value("LLM_MODEL", str, "llama3.1:8b")
LLM_MAX_CONCURRENCY = env_value("LLM_MAX_CONCURRENCY", int, 4)
LLM_TIMEOUT_S = env_value("LLM_TIMEOUT_S", float, 120.0)
EMBEDDING_DIMENSION = env_value("EMBEDDING_DIMENSION", int, 768)
LLM_JSON_RETRY_ROUNDS = env_value("LLM_JSON_RETRY_ROUNDS", int, 3)
LLM_MAX_TOOL_ROUNDS = env_value("LLM_MAX_TOOL_ROUNDS", int, 4)
QUERY_RECALL_LIMIT = env_value("QUERY_RECALL_LIMIT", int, 50)
QUERY_RERANK_POOL = env_value("QUERY_RERANK_POOL", int, 20)
QUERY_SEARCH_LIMIT = env_value("QUERY_SEARCH_LIMIT", int, 10)
INDEXER_DEFERRED_RETRY_ROUNDS = env_value("INDEXER_DEFERRED_RETRY_ROUNDS", int, 2)
INDEXER_MAX_WORKERS = env_value("INDEXER_MAX_WORKERS", int, 4)
INDEXER_PARSE_IDLE_TIMEOUT_S = env_value("INDEXER_PARSE_IDLE_TIMEOUT_S", float, 120.0)
INDEXER_PARSE_POOL_SIZE = env_value("INDEXER_PARSE_POOL_SIZE", int, 1)
# compile_commands.json flag source:
# "auto" resolves explicit → discovered → generated → heuristic; "off"
# keeps the heuristic wrapper flags; a path pins one DB file.
INDEXER_COMPILE_COMMANDS = env_value("INDEXER_COMPILE_COMMANDS", str, "auto")
INDEXER_COMPILE_DB_TIMEOUT_S = env_value("INDEXER_COMPILE_DB_TIMEOUT_S", int, 180)
INDEXER_COMPILE_DB_MAX_GROUPS = env_value("INDEXER_COMPILE_DB_MAX_GROUPS", int, 600)
# Heuristic fallback is the documented degradation (warn-only).
# Opt-in `true` escalates a compile-db fallback into a tally failure
# (exit code 1) for deployments that must never silently index with
# guessed flags.
INDEXER_COMPILE_DB_FALLBACK_FATAL = env_value("INDEXER_COMPILE_DB_FALLBACK_FATAL", str,
                                              "false")

# Websearch budgets (import-time env-overridable like the WS_* block in
# DEFAULTS): the per-package search budget, the per-root cap, the
# global per-API cache TTL, and the optional websearch rate limit.
WS_MAX_SEARCHES_PER_PACKAGE = env_value("WS_MAX_SEARCHES_PER_PACKAGE", int, 20)
WS_MAX_SEARCHES_PER_ROOT = env_value("WS_MAX_SEARCHES_PER_ROOT", int, 5)
WS_CACHE_TTL_S = env_value("WS_CACHE_TTL_S", int, 86400 * 30)
WS_REQUESTS_PER_MINUTE = env_value("WS_REQUESTS_PER_MINUTE", int, None)

ENV_PREFIX = "AI_LIBRARIAN_"

PROFILE_FIELDS = (
    "model",
    "base_url",
    "api_key",
    "temperature",
    "max_tokens",
    "requests_per_minute",
    "max_concurrency",
    "timeout_s",
    "json_retry_rounds",
    "max_tool_rounds",
    "embedding",
    "embedding_stack",
    "client",
    "api_version",
)
PROVIDER_FIELDS = ("base_url", "api_key_env", "requests_per_minute", "timeout_s")
TOP_LEVEL_FIELDS = (
    "providers",
    "llm",
    "index_store_uri",
    "source_lookup_paths",
    "snapshot_cache",
    "auto_index_max_packages",
    "max_summary_chars",
    "max_context_lines",
    "query",
    "indexer",
    "websearch",
    "mcp",
    "environment",
    "git_clone_hosts",
    "git_allow_file_targets",
)
EMBEDDING_LANE_FIELDS = (
    "model",
    "stack",
    "base_url",
    "api_key",
    "requests_per_minute",
    "timeout_s",
    "dimension",
    "dimensions",
    "client",
    "api_version",
)

DEFAULTS = {
    "providers": {},
    "llm": {
        "indexer_llm": {
            "model": LLM_MODEL,
            "base_url": LLM_BASE_URL,
        },
        "query_llm": {
            "model": LLM_MODEL,
            "base_url": LLM_BASE_URL,
        },
    },
    "index_store_uri": "sqlite://~/.ai_librarian/index.db",
    "source_lookup_paths": [],
    "snapshot_cache": True,
    # Git acquisition guardrails: "*" allows any clone host; `file:`
    # targets are rejected unless explicitly opted in.
    "git_clone_hosts": ["*"],
    "git_allow_file_targets": False,
    "auto_index_max_packages": 5,
    # Hard cap on per-symbol summary blurbs; mirrored by the summary
    # prompts ("<= N characters") and enforced by the response
    # validators and SymbolMetadata construction.
    "max_summary_chars": 300,
    # Cap on module-context lines (imports/includes/using/globals) in
    # summary prompts: provenance without flooding the prompt.
    "max_context_lines": 15,
    # Query serving knobs: recall width per channel before RRF fusion,
    # how many fused candidates the rerank prompt sees, and the default
    # result count of search_library (the CLI --limit default and the
    # MCP tool schema default all share it).
    "query": {
        "recall_limit": QUERY_RECALL_LIMIT,
        "rerank_pool": QUERY_RERANK_POOL,
        "search_limit": QUERY_SEARCH_LIMIT,
    },
    # Indexer knobs: how many extra worker rounds heal still-deferred
    # items whose dependencies completed during the run (0 disables
    # in-run repair; the ledger still defers them for the next run),
    # and the summary thread-pool width.
    "indexer": {
        "deferred_retry_rounds": INDEXER_DEFERRED_RETRY_ROUNDS,
        "max_workers": INDEXER_MAX_WORKERS,
        "parse_idle_timeout_s": INDEXER_PARSE_IDLE_TIMEOUT_S,
        "parse_pool_size": INDEXER_PARSE_POOL_SIZE,
        # compile_commands.json flag source: "auto" | "off" | explicit DB path.
        "compile_commands": INDEXER_COMPILE_COMMANDS,
        "compile_db_timeout_s": INDEXER_COMPILE_DB_TIMEOUT_S,
        "compile_db_max_groups": INDEXER_COMPILE_DB_MAX_GROUPS,
        # Escalation switch (string parsed in _materialize).
        "compile_db_fallback_fatal": INDEXER_COMPILE_DB_FALLBACK_FATAL,
    },
    "mcp": {
        # "stdio" (default, unchanged) or "http" (Streamable HTTP).
        "transport": "stdio",
        # HTTP-only knobs, ignored for stdio. Localhost bind by
        # default: the HTTP transport has no authentication story,
        # so never expose it beyond localhost without an auth proxy.
        "host": "127.0.0.1",
        "port": 8765,
        "path": "/mcp",
        # True = no server-side session state (stateless HTTP mode).
        "stateless": False,
    },
    "websearch": {
        # "fallback": index locally when possible, else websearch the
        # actually-used APIs of unresolvable externals (policy lane);
        # "never": fail fast like today, zero web I/O.
        "policy": "fallback",
        # Backend chain, first-with-results. Defaults to the keyless
        # backends only: keyed backends are opt-in (add them once their
        # environment keys exist) and must never make default config
        # error. SearXNG needs an instance URL, so it is opt-in too.
        "backends": [
            "duckduckgo",
            "yahoo",
        ],
        # SearXNG instance URL; required only when "searxng" is listed.
        "searxng_url": "",
        # Import-time env-overridable (see the constants block above).
        "max_results": env_value("WS_MAX_RESULTS", int, 5),
        "fetch_max_chars": env_value("WS_FETCH_MAX_CHARS", int, 24000),
        "timeout_s": env_value("WS_TIMEOUT_S", float, 20.0),
        # Distinct used APIs of one unknown module; the per-root cap on
        # how many of them get websearched (heavy roots are top-N
        # websearched per-API instead of queued for a reindex).
        "max_unknown_apis": env_value("WS_MAX_UNKNOWN_APIS", int, 8),
        # Run-wide search budget across all roots of one package run.
        "max_searches_per_package": WS_MAX_SEARCHES_PER_PACKAGE,
        # Per-root cap on how many APIs get websearched.
        "max_searches_per_root": WS_MAX_SEARCHES_PER_ROOT,
        # Global per-API cache TTL in seconds; 0 = never expire.
        "cache_ttl_s": WS_CACHE_TTL_S,
        # Optional websearch rate limit (requests/minute); None =
        # unlimited, matching the LLM profile's rate limiter pattern.
        "requests_per_minute": WS_REQUESTS_PER_MINUTE,
    },
    # Environment folder for missing dependencies (Part B). Disabled
    # by default: an empty root means no env is consulted and no
    # installer ever runs, so existing behavior is unchanged.
    # `install_policy`: "never" | "manual" | "auto".
    # `build_policy`: same enum; a second opt-in for build-based
    # methods (cmake install) that execute upstream build code.
    "environment": {
        "root": "",
        "install_policy": "never",
        "build_policy": "never",
        # Operator-named providers for install_policy=manual: a list of
        # {method, name, url?} dicts. Only these install under manual;
        # "auto" installs discovered proposals regardless.
        "providers": [],
    },
}
