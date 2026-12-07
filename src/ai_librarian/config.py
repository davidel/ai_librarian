"""Multi-profile configuration.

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

Both YAML (`.yaml`/`.yml`) and TOML (`.toml`, via `tomllib` or `tomli`)
parse into the same nested `dict` structure, so the rest of the config
layer never needs to know which format was read.

Why `load_config` returns a plain `Config` object rather than a raw dict:
the `Config` class wraps the dict and exposes typed attribute access
(`config.llm`, `config.indexer`, `config.websearch`, ...) plus strict
validation via `_materialize()`, so callers get `KeyError`-free,
type-checked configuration instead of `dict["a"]["b"]["c"]` guessing.
"""

import ast
import copy
import json
import logging
import os
from collections import namedtuple
from urllib.parse import urlsplit

import yaml

__all__ = [
    "ConfigError",
    "Config",
    "LlmProfile",
    "ModelStackEntry",
    "ProviderSpec",
    "load_config",
]


class ConfigError(ValueError):
  """Raised for malformed configuration (file, env, or override)."""


def _env_str(name, defval):
  """Import-time default resolved from `os.environ`; '' means unset."""
  value = os.getenv(name, "")
  return defval if value == "" else value


def _env_int(name, defval):
  """Integer default resolved from `os.environ` at import time.

  Malformed values fail loudly here: a silently ignored env var would
  send a mis-tuned deployment down an invisible path.
  """
  raw = os.getenv(name, "")
  if raw == "":
    return defval
  try:
    return int(raw)
  except ValueError:
    raise ConfigError(f"Invalid integer for {name}: {raw!r}") from None


def _env_float(name, defval):
  """Float default resolved from `os.environ` at import time."""
  raw = os.getenv(name, "")
  if raw == "":
    return defval
  try:
    return float(raw)
  except ValueError:
    raise ConfigError(f"Invalid float for {name}: {raw!r}") from None


# Built-in defaults. Each may be overridden at import time by a
# same-named environment variable (e.g. QUERY_RECALL_LIMIT=128) —
# the lowest precedence layer, below the config file and the
# `AI_LIBRARIAN_*` env mapping, so a config value still wins when set.
LLM_BASE_URL = _env_str("LLM_BASE_URL", "http://localhost:11434/v1")
LLM_MODEL = _env_str("LLM_MODEL", "llama3.1:8b")
LLM_MAX_CONCURRENCY = _env_int("LLM_MAX_CONCURRENCY", 4)
LLM_TIMEOUT_S = _env_float("LLM_TIMEOUT_S", 120.0)
EMBEDDING_DIMENSION = _env_int("EMBEDDING_DIMENSION", 768)
LLM_JSON_RETRY_ROUNDS = _env_int("LLM_JSON_RETRY_ROUNDS", 3)
LLM_MAX_TOOL_ROUNDS = _env_int("LLM_MAX_TOOL_ROUNDS", 4)
QUERY_RECALL_LIMIT = _env_int("QUERY_RECALL_LIMIT", 50)
QUERY_RERANK_POOL = _env_int("QUERY_RERANK_POOL", 20)
QUERY_SEARCH_LIMIT = _env_int("QUERY_SEARCH_LIMIT", 10)
INDEXER_DEFERRED_RETRY_ROUNDS = _env_int("INDEXER_DEFERRED_RETRY_ROUNDS", 2)
INDEXER_MAX_WORKERS = _env_int("INDEXER_MAX_WORKERS", 4)
INDEXER_PARSE_IDLE_TIMEOUT_S = _env_float("INDEXER_PARSE_IDLE_TIMEOUT_S", 120.0)
INDEXER_PARSE_POOL_SIZE = _env_int("INDEXER_PARSE_POOL_SIZE", 1)
# compile_commands.json flag source:
# "auto" resolves explicit → discovered → generated → heuristic; "off"
# keeps the heuristic wrapper flags; a path pins one DB file.
INDEXER_COMPILE_COMMANDS = _env_str("INDEXER_COMPILE_COMMANDS", "auto")
INDEXER_COMPILE_DB_TIMEOUT_S = _env_int("INDEXER_COMPILE_DB_TIMEOUT_S", 180)
INDEXER_COMPILE_DB_MAX_GROUPS = _env_int("INDEXER_COMPILE_DB_MAX_GROUPS", 600)
# Heuristic fallback is the documented degradation (warn-only).
# Opt-in `true` escalates a compile-db fallback into a tally failure
# (exit code 1) for deployments that must never silently index with
# guessed flags.
INDEXER_COMPILE_DB_FALLBACK_FATAL = _env_str("INDEXER_COMPILE_DB_FALLBACK_FATAL",
                                             "false")

# Websearch budgets (import-time env-overridable like the WS_* block in
# DEFAULTS): the per-package search budget, the per-root cap, the
# global per-API cache TTL, and the optional websearch rate limit.
WS_MAX_SEARCHES_PER_PACKAGE = _env_int("WS_MAX_SEARCHES_PER_PACKAGE", 20)
WS_MAX_SEARCHES_PER_ROOT = _env_int("WS_MAX_SEARCHES_PER_ROOT", 5)
WS_CACHE_TTL_S = _env_int("WS_CACHE_TTL_S", 86400 * 30)
WS_REQUESTS_PER_MINUTE = _env_int("WS_REQUESTS_PER_MINUTE", None)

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
    "lookup_paths",
    "auto_index_max_packages",
    "max_summary_chars",
    "max_context_lines",
    "query",
    "indexer",
    "websearch",
    "git_clone_hosts",
    "git_allow_file_targets",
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
    "lookup_paths": {
        "symbol": "auto",
        "package": "auto"
    },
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
        "max_results": _env_int("WS_MAX_RESULTS", 5),
        "fetch_max_chars": _env_int("WS_FETCH_MAX_CHARS", 24000),
        "timeout_s": _env_float("WS_TIMEOUT_S", 10.0),
        # Distinct used APIs of one unknown module; the per-root cap on
        # how many of them get websearched (heavy roots are top-N
        # websearched per-API instead of queued for a reindex).
        "max_unknown_apis": _env_int("WS_MAX_UNKNOWN_APIS", 8),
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
}


def _as_bool(value, name):
  """Parse `value` as a bool for config field `name`.

  Accepts Python bools and strings ("1/true/yes/on", "0/false/no/off/"").
  Raises ConfigError on unparseable input.
  """
  if isinstance(value, bool):
    return value
  if isinstance(value, str):
    low = value.strip().lower()
    if low in ("1", "true", "yes", "on"):
      return True
    if low in ("0", "false", "no", "off", ""):
      return False
  raise ConfigError(f"Invalid boolean for {name}: {value!r}")


def _as_float(value, name):
  """Parse `value` as a float for config field `name`.

  Rejects bool (subclass of int but not a real number here). Raises
  ConfigError on unparseable input.
  """
  if isinstance(value, bool):
    raise ConfigError(f"Config field {name} must be a number")
  if isinstance(value, (int, float)):
    return float(value)
  if isinstance(value, str):
    try:
      return float(value)
    except ValueError:
      pass
  raise ConfigError(f"Config field {name} must be a number, got {value!r}")


def _as_int(value, name):
  """Parse `value` as an int for config field `name`.

  Rejects bool. Accepts float only when it represents a whole number.
  Raises ConfigError on unparseable input.
  """
  if isinstance(value, bool):
    raise ConfigError(f"Config field {name} must be an integer")
  if isinstance(value, int):
    return int(value)
  if isinstance(value, float) and value.is_integer():
    return int(value)
  if isinstance(value, str):
    try:
      return int(value)
    except ValueError:
      pass
  raise ConfigError(f"Config field {name} must be an integer, got {value!r}")


def _as_int_or_none(value, name):
  """Int-or-None parse for config field `name`.

  None (or the string "none"/"") means unlimited; an integer or
  integer-string is returned as-is. Bool is rejected (bool is an int
  subclass, but not a meaningful rate here). Raises ConfigError on
  unparseable input.
  """
  if value is None:
    return None
  if isinstance(value, bool):
    raise ConfigError(f"Config field {name} must be an integer or null")
  if isinstance(value, int):
    return value
  if isinstance(value, str):
    low = value.strip().lower()
    if low in ("", "none", "null"):
      return None
    try:
      return int(low)
    except ValueError:
      raise ConfigError(
          f"Config field {name} must be an integer or null: {value!r}") from None
  raise ConfigError(f"Config field {name} must be an integer or null")


def _as_str(value, name):
  """Return `value` if it is a str, else raise ConfigError for field `name`."""
  if not isinstance(value, str):
    raise ConfigError(f"Config field {name} must be a string, got {value!r}")
  return value


def _require(name, value):
  """Return `value` if non-empty, else raise ConfigError for field `name`."""
  if value is None or value == "":
    raise ConfigError(f"Config field {name} is required")
  return value


def key_path(path):
  """Human-readable dotted name for an env-style config path."""
  return "__".join(str(p) for p in path)


class LlmProfile:
  """One named LLM endpoint definition with a resolved model stack.

  `model` keeps the raw (possibly stacked) string for display; `stack`
  holds one resolved `ModelStackEntry` per comma-separated element in
  tried-left-to-right order.
  """

  def __init__(self,
               name,
               model,
               stack,
               base_url=LLM_BASE_URL,
               api_key=None,
               temperature=None,
               max_tokens=None,
               requests_per_minute=None,
               max_concurrency=None,
               timeout_s=None,
               json_retry_rounds=None,
               max_tool_rounds=None,
               embedding=None,
               embedding_stack=None):
    """Create one LLM profile with resolved transport fields."""
    self.name = name
    self.model = _require("model", _as_str(model, "model"))
    self.stack = list(stack)
    self.base_url = _as_str(base_url, "base_url")
    self.api_key = api_key
    self.temperature = (None if temperature is None else _as_float(
        temperature, "temperature"))
    self.max_tokens = (None if max_tokens is None else _as_int(
        max_tokens, "max_tokens"))
    # None = unlimited: the profile is unthrottled unless the config
    # names a rate explicitly.
    self.requests_per_minute = (None if requests_per_minute is None else _as_float(
        requests_per_minute, "requests_per_minute"))
    self.max_concurrency = (LLM_MAX_CONCURRENCY if max_concurrency is None else _as_int(
        max_concurrency, "max_concurrency"))
    self.timeout_s = (LLM_TIMEOUT_S if timeout_s is None else _as_float(
        timeout_s, "timeout_s"))
    self.json_retry_rounds = (LLM_JSON_RETRY_ROUNDS
                              if json_retry_rounds is None else self._positive_int(
                                  json_retry_rounds, "json_retry_rounds"))
    self.max_tool_rounds = (LLM_MAX_TOOL_ROUNDS if max_tool_rounds is None else
                            self._positive_int(max_tool_rounds, "max_tool_rounds"))
    self.embedding = dict(embedding or {})
    self.embedding_stack = list(embedding_stack or [])

  @staticmethod
  def _positive_int(value, name):
    """`_as_int` + a >=1 guard, shared by the two round-budget fields."""
    parsed = _as_int(value, name)
    if parsed < 1:
      raise ConfigError(f"Config field {name} must be >= 1, got {parsed!r}")
    return parsed

  @property
  def embedding_model(self):
    """Primary embed-lane model, or None when the chat model is shared."""
    return self.embedding_stack[0].model if self.embedding_stack else None

  @property
  def embedding_dimension(self):
    """Embedding dimension for the profile's embedding lane."""
    raw = self.embedding.get("dimension", EMBEDDING_DIMENSION)
    return _as_int(raw, "embedding.dimension")

  def to_dict(self):
    """Serialize LlmProfile to a plain dict."""
    return {
        "name": self.name,
        "model": self.model,
        "stack": [dict(entry._asdict()) for entry in self.stack],
        "base_url": self.base_url,
        "api_key": self.api_key,
        "temperature": self.temperature,
        "max_tokens": self.max_tokens,
        "requests_per_minute": self.requests_per_minute,
        "max_concurrency": self.max_concurrency,
        "timeout_s": self.timeout_s,
        "json_retry_rounds": self.json_retry_rounds,
        "max_tool_rounds": self.max_tool_rounds,
        "embedding": dict(self.embedding),
        "embedding_stack": [dict(entry._asdict()) for entry in self.embedding_stack],
    }

  def redacted_dict(self):
    """Return to_dict minus the API key."""
    raw = self.to_dict()
    raw["api_key"] = "***" if raw["api_key"] else None
    raw["embedding"] = dict(raw["embedding"])
    raw["embedding_stack"] = [
        dict(entry, api_key="***" if entry["api_key"] else None)
        for entry in raw["embedding_stack"]
    ]
    raw["stack"] = [
        dict(entry, api_key="***" if entry["api_key"] else None)
        for entry in raw["stack"]
    ]
    return raw


ModelStackEntryBase = namedtuple(
    "ModelStackEntryBase",
    [
        "raw",
        "provider",
        "model",
        "base_url",
        "api_key",
        "requests_per_minute",
        "timeout_s",
        "client",
        "api_version",
    ],
)


class ModelStackEntry(ModelStackEntryBase):
  """One resolved element of a profile's model stack.

  Read-only record: the element exactly as written in the config
  (`raw`), the registry provider it resolved to (or `None` for a bare
  endpoint), the verbatim model string, and the effective transport
  fields after provider-default overlay.
  """


ProviderSpecBase = namedtuple(
    "ProviderSpecBase",
    [
        "name",
        "base_url",
        "api_key_env",
        "requests_per_minute",
        "timeout_s",
    ],
)


class ProviderSpec(ProviderSpecBase):
  """`[providers.<name>]` registry entry. Read-only record."""
  pass


class Config:
  """Resolved runtime configuration.

  Holds all resolved knobs for one process: providers, LLM profiles,
  index store URI, source lookup paths, embedding dimension, websearch
  policy, and failure tally. Built once by `load_config` and shared
  across the CLI, MCP server, indexer, and query layers.
  """

  def __init__(self):
    """Create an empty Config; populated by `_materialize`."""
    self.providers = {}
    self.profiles = {}
    self.index_store_uri = DEFAULTS["index_store_uri"]
    self.source_lookup_paths = []
    self.snapshot_cache = True
    self.git_clone_hosts = list(DEFAULTS["git_clone_hosts"])
    self.git_allow_file_targets = DEFAULTS["git_allow_file_targets"]
    self.lookup_paths = {"symbol": "auto", "package": "auto"}
    self.auto_index_max_packages = 5
    self.max_summary_chars = DEFAULTS["max_summary_chars"]
    self.max_context_lines = DEFAULTS["max_context_lines"]
    self.query = dict(DEFAULTS["query"])
    self.indexer = dict(DEFAULTS["indexer"])
    self.websearch = {
        "policy": DEFAULTS["websearch"]["policy"],
        "backends": list(DEFAULTS["websearch"]["backends"]),
        "backend_keys": {},
        "brightdata_zone": "",
        "searxng_url": "",
        "max_results": DEFAULTS["websearch"]["max_results"],
        "fetch_max_chars": DEFAULTS["websearch"]["fetch_max_chars"],
        "timeout_s": DEFAULTS["websearch"]["timeout_s"],
        "max_unknown_apis": DEFAULTS["websearch"]["max_unknown_apis"],
    }

  def llm_profile(self, name):
    profile = self.profiles.get(name)
    if profile is None:
      raise ConfigError(
          f"Unknown LLM profile {name!r} (have: {sorted(self.profiles)!r})")
    return profile


def _env_api_key(api_key_env, environ):
  """Read an API key from `environ[api_key_env]`; returns None if unset."""
  if not api_key_env:
    return None
  return environ.get(api_key_env)


def _parse_stack(raw_value, name, providers):
  """Split a model string into entries; validate provider prefixes loudly.

  Disambiguation rule: an element is a provider reference iff its head
  segment (before the first `:`) names a registered provider. Bare
  elements are model strings passed verbatim — Ollama tags like
  `llama3.1:8b` are single-colon by ecosystem convention and therefore
  stay verbatim. An element with **two or more colons** whose head is
  not a registered provider is a typo'd provider reference
  (`provider:model[:modifier]` shape) and raises a loud `ConfigError`
  instead of silently 404ing.

  Model-stack string format (comma-separated elements):

    "model-a"                              -> bare model, fall back to profile defaults
    "model-a,model-b@provider"             -> primary + stack failover (chat only)
    "provider:model[:modifier]"            -> provider-prefixed entry
    "openai:gpt-4o,anthropic:claude-3"     -> multi-provider stack

  Data format (each entry dict in the returned list):

    {
        "raw": "openai:gpt-4o",            # verbatim element as written
        "provider": "openai",              # resolved provider name (None for bare)
        "model": "gpt-4o",                 # verbatim model string after the provider prefix
    }

    Bare model entry:
    {
        "raw": "gpt-4o",
        "provider": None,
        "model": "gpt-4o",
    }

  Resolution precedence (provider-prefixed wins over lane/profile/global):
    * provider-prefixed: registry base_url/api_key_env/rpm/timeout_s
    * bare: lane value -> profile value -> global LLM_BASE_URL/LLM_DEFAULT_RPM

  Raises ConfigError if an element names an unknown provider (typo'd
  provider reference raises loudly instead of silently 404ing).
  """
  if raw_value is None:
    raise ConfigError(f"Config field {name} is required")
  if not isinstance(raw_value, str):
    raise ConfigError(f"Config field {name} must be a string, got {raw_value!r}")
  entries = []
  for part in raw_value.split(","):
    part = part.strip()
    if not part:
      raise ConfigError(f"Empty model stack entry in {name}: {raw_value!r}")
    head, sep, rest = part.partition(":")
    if sep and head in providers:
      entries.append({"raw": part, "provider": head, "model": rest})
      continue
    if sep and part.count(":") >= 2:
      raise ConfigError(
          f"Unknown provider {head!r} in {name} {part!r} (registered: {sorted(providers)!r}); bare model"
          " strings must not contain a provider prefix")
    entries.append({"raw": part, "provider": None, "model": part})
  return entries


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


def _resolve_embedding_lane(profile_raw, name, providers, profile_rpm, profile_timeout,
                            environ):
  """Resolve a profile's `embedding:` lane into stack-entry dicts, or None.

  The lane is explicit: an omitted block means "share the chat model
  and stack" (legacy behavior), but a present block must name `model`
  and rejects unknown keys. The optional comma-separated `stack`
  extends the primary model the same way the chat `model` string does.
  Lane base_url/api_key/rpm/timeout default to the profile values (and
  only then to the global defaults), and `provider:`-prefixed elements
  overlay the `[providers.*]` registry entry exactly like chat entries
  do — including taking their api key solely from `api_key_env`.
  """
  lane = profile_raw.get("embedding")
  if lane is None:
    return None
  if not isinstance(lane, dict):
    raise ConfigError(f"The llm.{name}.embedding must be a table")
  unknown = set(lane) - set(EMBEDDING_LANE_FIELDS)
  if unknown:
    raise ConfigError(f"Unknown llm.{name}.embedding fields: {sorted(unknown)!r}"
                      f" (allowed: {list(EMBEDDING_LANE_FIELDS)!r})")
  if lane.get("model") in (None, ""):
    raise ConfigError(
        f"llm.{name}.embedding.model is required when an embedding block is"
        " present (omit the whole block to share the chat model)")
  lane_rpm = (profile_rpm if lane.get("requests_per_minute") is None else _as_float(
      lane["requests_per_minute"], f"llm.{name}.embedding.requests_per_minute"))
  lane_timeout = (profile_timeout if lane.get("timeout_s") is None else _as_float(
      lane["timeout_s"], f"llm.{name}.embedding.timeout_s"))
  if lane.get("dimension") is not None:
    _as_int(lane["dimension"], f"llm.{name}.embedding.dimension")
  lane_dimensions = (None if lane.get("dimensions") is None else _as_int(
      lane["dimensions"], f"llm.{name}.embedding.dimensions"))
  if lane_dimensions is not None and lane.get("dimension") is not None:
    if _as_int(lane["dimension"], "dimension") != lane_dimensions:
      raise ConfigError(
          f"llm.{name}.embedding.dimension ({lane['dimension']}) must equal"
          f" llm.{name}.embedding.dimensions ({lane_dimensions}) when both are"
          " set")
  elif lane_dimensions is not None:
    lane["dimension"] = lane_dimensions
  elif lane.get("dimension") is not None:
    lane["dimensions"] = _as_int(lane["dimension"], "dimension")
  client = lane.get("client") or profile_raw.get("client") or "openai"
  if client not in ("openai", "azure"):
    raise ConfigError(f"llm.{name}.embedding.client must be 'openai' or 'azure', got"
                      f" {client!r}")
  api_version = (lane.get("api_version") or profile_raw.get("api_version"))
  model_text = _as_str(lane["model"], f"llm.{name}.embedding.model")
  stack_text = (None if lane.get("stack") in (None, "") else _as_str(
      lane["stack"], f"llm.{name}.embedding.stack"))
  combined = model_text if stack_text is None else f"{model_text},{stack_text}"
  stack = _parse_stack(combined, f"llm.{name}.embedding.model", providers)
  model_slugs = {meta["model"] for meta in stack}
  if len(model_slugs) > 1:
    raise ConfigError(
        f"llm.{name}.embedding entries must all name the same model (got"
        f" {sorted(model_slugs)!r}): embedding models cannot be rotated like"
        " chat models — vectors from different models live in different"
        " spaces and comparing them is meaningless; use the comma stack for"
        " failover replicas of one model on different endpoints")
  lane_base_url = lane.get("base_url")
  lane_api_key = lane.get("api_key")
  for meta in stack:
    provider = providers.get(meta["provider"])
    if provider is None:
      # Bare model: lane value, then profile value, then global default.
      meta["base_url"] = (lane_base_url if lane_base_url is not None else
                          profile_raw.get("base_url", LLM_BASE_URL))
      meta["api_key"] = (lane_api_key
                         if lane_api_key is not None else profile_raw.get("api_key"))
      meta["requests_per_minute"] = lane_rpm
      meta["timeout_s"] = lane_timeout
      meta["client"] = client
      meta["api_version"] = api_version
    else:
      # Provider-prefixed model: the registry entry owns the endpoint
      # and the key (same rule as chat entries).
      meta["base_url"] = provider.base_url
      meta["api_key"] = _env_api_key(provider.api_key_env, environ)
      meta["requests_per_minute"] = (provider.requests_per_minute
                                     if provider.requests_per_minute is not None else
                                     lane_rpm)
      meta["timeout_s"] = (provider.timeout_s
                           if provider.timeout_s is not None else lane_timeout)
      meta["client"] = client
      meta["api_version"] = api_version
  return stack


def _load_provider_registry(raw_providers):
  """Build a {name: Provider} map from raw provider specs."""
  providers = {}
  for name, raw in (raw_providers or {}).items():
    if not isinstance(raw, dict):
      raise ConfigError(f"The providers.{name} must be a table")
    unknown = set(raw) - set(PROVIDER_FIELDS)
    if unknown:
      raise ConfigError(
          f"Unknown field in providers.{name}: {sorted(unknown)!r} (allowed: {list(PROVIDER_FIELDS)!r})"
      )
    base_url = raw.get("base_url")
    providers[name] = ProviderSpec(
        name=name,
        base_url=_require(
            f"providers.{name}.base_url", base_url if base_url is None else _as_str(
                base_url, f"providers.{name}.base_url")),
        api_key_env=(None if raw.get("api_key_env") is None else _as_str(
            raw["api_key_env"], f"providers.{name}.api_key_env")),
        requests_per_minute=raw.get("requests_per_minute"),
        timeout_s=raw.get("timeout_s"),
    )
  return providers


def _read_config_file(path):
  """Load a TOML/YAML config file into a dict; empty dict if missing."""
  with open(path) as handle:
    text = handle.read()
  if path.endswith((".yaml", ".yml")):
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
      raise ConfigError("Config root must be a mapping")
    return data
  try:
    import tomllib
  except ImportError:  # pragma: no cover - py<3.11 fallback
    import tomli as tomllib
  return tomllib.loads(text)


def _deep_merge(base, overlay):
  """Recursively merge `overlay` into `base`; scalars replaced."""
  for key, value in overlay.items():
    if isinstance(value, dict) and isinstance(base.get(key), dict):
      _deep_merge(base[key], value)
    else:
      base[key] = value


def _env_overrides_tree(environ):
  """Flatten `AI_LIBRARIAN_*` env vars into a nested config dict.

  Environment variables use `__` as a path separator into the nested
  config structure, all lowercased:

    AI_LIBRARIAN_QUERY__RECALL_LIMIT=128
    AI_LIBRARIAN_INDEXER__MAX_WORKERS=8
    AI_LIBRARIAN_LLM__INDEXER_LLM__MODEL=my-model

  Data format:

    # environ:
    {
        "AI_LIBRARIAN_QUERY__RECALL_LIMIT": "128",
        "AI_LIBRARIAN_INDEXER__MAX_WORKERS": "8",
        "AI_LIBRARIAN_LLM__INDEXER_LLM__MODEL": "my-model",
    }

    # becomes nested tree:
    {
        "query": {"__value__": {"recall_limit": {"__value__": "128"}}},
        "indexer": {"__value__": {"max_workers": {"__value__": "8"}}},
        "llm": {
            "__value__": {
                "indexer_llm": {"__value__": {"model": {"__value__": "my-model"}}}
            }
        },
    }

    # which _materialize_env_tree flattens to leaf values:
    {
        "query": {"recall_limit": "128"},
        "indexer": {"max_workers": "8"},
        "llm": {"indexer_llm": {"model": "my-model"}},
    }

  AI_LIBRARIAN_CONFIG itself is skipped (it points at a config file,
  not a leaf value). Any segment that is empty after splitting raises
  ConfigError (e.g. trailing/leading `__` or double `__`).
  """
  tree = {}
  for key in sorted(environ):
    if not key.startswith(ENV_PREFIX) or key == "AI_LIBRARIAN_CONFIG":
      continue
    path = [p.lower() for p in key[len(ENV_PREFIX):].split("__")]
    if any(not p for p in path):
      raise ConfigError(f"Malformed environment key {key!r}")
    node = tree
    for segment in path:
      node = node.setdefault(segment, {})
    node["__value__"] = environ[key]
  return tree


def _materialize_env_tree(tree):
  """Flatten nested env-override tree into a leaf-value dict.

  Recursively descends the tree built by _env_overrides_tree. At each
  node, if a ``__value__`` key exists, that scalar wins over any child
  keys (env vars always name a single leaf). Otherwise descend into
  children and keep the child's ``__value__`` if present, else the
  child dict itself.

  Data format (input -> output):

    Input (from _env_overrides_tree):
      {
          "query": {"__value__": {"recall_limit": {"__value__": "128"}}},
          "indexer": {"max_workers": {"__value__": "8"}},
      }

    Output:
      {
          "query": {"recall_limit": "128"},
          "indexer": {"max_workers": "8"},
      }
  """
  out = {}
  for key, value in tree.items():
    if key == "__value__":
      out[key] = value
      continue
    child = _materialize_env_tree(value)
    out[key] = child.get("__value__", child)
  return out


def _env_list_value(text):
  """Parse an env-provided string that must land on a list-typed key.

  Both spellings work: a JSON array (`'["tavily", "brave"]'`) or a
  comma-separated list (`'tavily, brave'`); empty/blank entries are
  dropped so `a,,b` stays a two-element list. Unparseable JSON is
  rejected loudly instead of silently becoming a scalar string (a
  bare scalar can never satisfy the list validators).
  """
  text = text.strip()
  if text.startswith("["):
    try:
      parsed = json.loads(text)
    except ValueError as error:
      raise ConfigError(
          f"env override looks like a JSON array but does not parse: {error}"
      ) from error
    if not isinstance(parsed, list):
      raise ConfigError("env override JSON must be an array for list keys")
    return parsed
  return [item.strip() for item in text.split(",") if item.strip()]


def _validate_known_keys(raw):
  """Reject any config keys not in the allowed schema."""
  unknown_top = set(raw) - set(TOP_LEVEL_FIELDS)
  if unknown_top:
    raise ConfigError(
        f"Unknown config fields: {sorted(unknown_top)!r} (allowed: {list(TOP_LEVEL_FIELDS)!r})"
    )
  for profile_name, profile_raw in raw.get("llm", {}).items():
    if not isinstance(profile_raw, dict):
      raise ConfigError(f"The llm.{profile_name} must be a table")
    unknown = set(profile_raw) - set(PROFILE_FIELDS)
    if unknown:
      raise ConfigError(
          f"Unknown llm.{profile_name} fields: {sorted(unknown)!r} (allowed: {list(PROFILE_FIELDS)!r})"
      )
    embedding_raw = profile_raw.get("embedding")
    if embedding_raw is not None:
      if not isinstance(embedding_raw, dict):
        raise ConfigError(f"The llm.{profile_name}.embedding must be a table")
      unknown_lane = set(embedding_raw) - set(EMBEDDING_LANE_FIELDS)
      if unknown_lane:
        raise ConfigError(
            f"Unknown llm.{profile_name}.embedding fields: {sorted(unknown_lane)!r}"
            f" (allowed: {list(EMBEDDING_LANE_FIELDS)!r})")


def _client_flavor(raw, name):
  """Profile-level transport flavor ('openai' | 'azure'), lane-overridable."""
  client = raw.get("client") or "openai"
  if client not in ("openai", "azure"):
    raise ConfigError(f"llm.{name}.client must be 'openai' or 'azure', got {client!r}")
  return client


def _materialize_profile(name, raw, providers, environ):
  """Build one `LlmProfile` from raw config + providers + environ."""
  entries_meta = _parse_stack(raw.get("model"), f"llm.{name}.model", providers)
  profile_client = _client_flavor(raw, name)
  profile_api_version = raw.get("api_version")
  profile_rpm = (None if raw.get("requests_per_minute") is None else _as_float(
      raw["requests_per_minute"], f"llm.{name}.requests_per_minute"))
  profile_json_retry_rounds = (None if raw.get("json_retry_rounds") is None else
                               _as_int(raw["json_retry_rounds"],
                                       f"llm.{name}.json_retry_rounds"))
  profile_max_tool_rounds = (None if raw.get("max_tool_rounds") is None else _as_int(
      raw["max_tool_rounds"], f"llm.{name}.max_tool_rounds"))
  profile_timeout = (LLM_TIMEOUT_S if raw.get("timeout_s") is None else _as_float(
      raw["timeout_s"], f"llm.{name}.timeout_s"))
  stack = []
  for meta in entries_meta:
    if meta["provider"] is not None:
      # Registry provider: inherit transport fields from the registry,
      # falling back to profile-level (then global) defaults.
      provider = providers[meta["provider"]]
      entry_rpm = (provider.requests_per_minute
                   if provider.requests_per_minute is not None else profile_rpm)
      entry_timeout = (provider.timeout_s
                       if provider.timeout_s is not None else profile_timeout)
      stack.append(
          ModelStackEntry(
              raw=meta["raw"],
              provider=meta["provider"],
              model=meta["model"],
              base_url=provider.base_url,
              api_key=_env_api_key(provider.api_key_env, environ),
              requests_per_minute=entry_rpm,
              timeout_s=entry_timeout,
              client=profile_client,
              api_version=profile_api_version,
          ))
    else:
      stack.append(
          ModelStackEntry(
              raw=meta["raw"],
              provider=None,
              model=meta["model"],
              base_url=raw.get("base_url", LLM_BASE_URL),
              api_key=raw.get("api_key"),
              requests_per_minute=profile_rpm,
              timeout_s=profile_timeout,
              client=profile_client,
              api_version=profile_api_version,
          ))
  return LlmProfile(
      name=name,
      model=raw.get("model"),
      stack=stack,
      base_url=stack[0].base_url,
      api_key=stack[0].api_key,
      temperature=raw.get("temperature"),
      max_tokens=raw.get("max_tokens"),
      json_retry_rounds=profile_json_retry_rounds,
      max_tool_rounds=profile_max_tool_rounds,
      requests_per_minute=profile_rpm,
      max_concurrency=(LLM_MAX_CONCURRENCY if raw.get("max_concurrency") is None else
                       _as_int(raw["max_concurrency"], f"llm.{name}.max_concurrency")),
      timeout_s=profile_timeout,
      embedding=raw.get("embedding") or {},
      embedding_stack=[
          ModelStackEntry(
              raw=meta["raw"],
              provider=meta["provider"],
              model=meta["model"],
              base_url=meta["base_url"],
              api_key=meta["api_key"],
              requests_per_minute=meta["requests_per_minute"],
              timeout_s=meta["timeout_s"],
              client=meta["client"],
              api_version=meta["api_version"],
          ) for meta in (_resolve_embedding_lane(raw, name, providers, profile_rpm,
                                                 profile_timeout, environ) or [])
      ],
  )


def _materialize(raw, environ):
  """Build `Config` from raw dict, providers, and env overrides."""
  config = Config()
  config.providers = _load_provider_registry(raw.get("providers"))
  raw_llm = raw.get("llm", {})
  for profile_name, profile_raw in raw_llm.items():
    config.profiles[profile_name] = _materialize_profile(profile_name, profile_raw,
                                                         config.providers, environ)
  config.index_store_uri = _as_str(raw["index_store_uri"], "index_store_uri")
  paths = raw.get("source_lookup_paths", [])
  if isinstance(paths, str):
    # env vars are strings: accept JSON arrays and comma lists
    # (`AI_LIBRARIAN_SOURCE_LOOKUP_PATHS`) the same as file config.
    paths = _env_list_value(paths)
  if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
    raise ConfigError("The source_lookup_paths must be a list of strings")
  config.source_lookup_paths = list(paths)
  config.snapshot_cache = _as_bool(raw.get("snapshot_cache", True), "snapshot_cache")
  hosts = raw.get("git_clone_hosts")
  if hosts is None:
    hosts = DEFAULTS["git_clone_hosts"]
  if isinstance(hosts, str):
    # Single scalar accepts the same shapes as the list form.
    hosts = _env_list_value(hosts)
  if not isinstance(hosts, list) or not all(isinstance(h, str)
                                            for h in hosts) or not hosts:
    raise ConfigError("The git_clone_hosts must be a non-empty list of strings "
                      '(use "*" to allow any host)')
  config.git_clone_hosts = list(hosts)
  config.git_allow_file_targets = _as_bool(raw.get("git_allow_file_targets", False),
                                           "git_allow_file_targets")
  lookup = raw.get("lookup_paths", {})
  if not isinstance(lookup, dict):
    raise ConfigError("The lookup_paths must be a table")
  for key in ("symbol", "package"):
    value = lookup.get(key, "auto")
    if value not in ("auto", "first_match", "ask"):
      raise ConfigError(f"The lookup_paths.{key} must be one of 'auto', "
                        "'first_match', 'ask'")
    config.lookup_paths[key] = value
  config.auto_index_max_packages = _as_int(raw.get("auto_index_max_packages", 5),
                                           "auto_index_max_packages")
  config.max_summary_chars = _as_int(
      raw.get("max_summary_chars", DEFAULTS["max_summary_chars"]), "max_summary_chars")
  if config.max_summary_chars <= 0:
    raise ConfigError("The max_summary_chars must be a positive integer")
  config.max_context_lines = _as_int(
      raw.get("max_context_lines", DEFAULTS["max_context_lines"]), "max_context_lines")
  if config.max_context_lines <= 0:
    raise ConfigError("The max_context_lines must be a positive integer")
  _materialize_query(raw.get("query") or {}, config)
  _materialize_indexer(raw.get("indexer") or {}, config)
  _materialize_websearch(raw.get("websearch") or {}, config, environ)
  return config


def _materialize_query(raw_query, config):
  """Resolve the [query] table onto the Config instance.

  Three positive-integer knobs; unknown keys are rejected with the
  allowed set named, matching the websearch table's strictness.
  """
  allowed = frozenset(DEFAULTS["query"])
  unknown = set(raw_query) - allowed
  if unknown:
    raise ConfigError(f"Unknown query fields: {sorted(unknown)!r} "
                      f"(allowed: {sorted(allowed)!r})")
  for key in sorted(allowed):
    value = _as_int(raw_query.get(key, DEFAULTS["query"][key]), f"query.{key}")
    if value <= 0:
      raise ConfigError(f"The query.{key} must be a positive integer")
    config.query[key] = value


def _materialize_indexer(raw_indexer, config):
  """Resolve the [indexer] table onto the Config instance.

  Two non-negative integer knobs: the in-run repair round cap and the
  summary thread-pool width (floored at 1). Unknown keys are rejected
  with the allowed set named, matching the query table's strictness.
  """
  allowed = frozenset(DEFAULTS["indexer"])
  unknown = set(raw_indexer) - allowed
  if unknown:
    raise ConfigError(f"Unknown indexer fields: {sorted(unknown)!r} "
                      f"(allowed: {sorted(allowed)!r})")
  rounds = _as_int(
      raw_indexer.get("deferred_retry_rounds",
                      DEFAULTS["indexer"]["deferred_retry_rounds"]),
      "indexer.deferred_retry_rounds")
  if rounds < 0:
    raise ConfigError("The indexer.deferred_retry_rounds must be non-negative")
  workers = _as_int(raw_indexer.get("max_workers", DEFAULTS["indexer"]["max_workers"]),
                    "indexer.max_workers")
  if workers < 1:
    raise ConfigError("The indexer.max_workers must be a positive integer")
  idle_s = _as_float(
      raw_indexer.get("parse_idle_timeout_s",
                      DEFAULTS["indexer"]["parse_idle_timeout_s"]),
      "indexer.parse_idle_timeout_s")
  if idle_s <= 0:
    raise ConfigError("The indexer.parse_idle_timeout_s must be positive")
  pool_size = _as_int(
      raw_indexer.get("parse_pool_size", DEFAULTS["indexer"]["parse_pool_size"]),
      "indexer.parse_pool_size")
  if pool_size < 1:
    raise ConfigError("The indexer.parse_pool_size must be a positive integer")
  compile_commands = _as_str(
      raw_indexer.get("compile_commands", DEFAULTS["indexer"]["compile_commands"]),
      "indexer.compile_commands")
  if not compile_commands:
    compile_commands = "auto"
  if (compile_commands not in ("auto", "off") and not compile_commands.startswith("/")):
    raise ConfigError(
        "The indexer.compile_commands must be 'auto', 'off' or an absolute "
        f"path, got {compile_commands!r}")
  compile_db_timeout_s = _as_int(
      raw_indexer.get("compile_db_timeout_s",
                      DEFAULTS["indexer"]["compile_db_timeout_s"]),
      "indexer.compile_db_timeout_s")
  if compile_db_timeout_s <= 0:
    raise ConfigError("The indexer.compile_db_timeout_s must be a positive "
                      "integer")
  compile_db_max_groups = _as_int(
      raw_indexer.get("compile_db_max_groups",
                      DEFAULTS["indexer"]["compile_db_max_groups"]),
      "indexer.compile_db_max_groups")
  if compile_db_max_groups < 1:
    raise ConfigError("The indexer.compile_db_max_groups must be a positive "
                      "integer")
  compile_db_fallback_fatal = _as_bool(
      raw_indexer.get("compile_db_fallback_fatal",
                      DEFAULTS["indexer"]["compile_db_fallback_fatal"]),
      "indexer.compile_db_fallback_fatal")
  config.indexer = {
      "deferred_retry_rounds": rounds,
      "max_workers": workers,
      "parse_idle_timeout_s": idle_s,
      "parse_pool_size": pool_size,
      "compile_commands": compile_commands,
      "compile_db_timeout_s": compile_db_timeout_s,
      "compile_db_max_groups": compile_db_max_groups,
      "compile_db_fallback_fatal": compile_db_fallback_fatal,
  }


#: Websearch backends that authenticate through a named environment
#: variable instead of the config file (secrets never live in TOML).
_BACKEND_KEY_ENV = {
    "tavily": "TAVILY_API_KEY",
    "brave": "BRAVE_API_KEY",
    "google": "GOOGLE_API_KEY",
    "serper": "SERPER_API_KEY",
    "serpapi": "SERPAPI_API_KEY",
    "brightdata": "BRIGHTDATA_API_KEY",
}


def _materialize_websearch(raw_websearch, config, environ):
  """Resolve the [websearch] table onto the Config instance.

  Backends are validated as a list of known names (case-insensitive,
  deduplicated, first occurrence wins). Keyed backends whose
  environment variable is unset are dropped from the chain with a
  warning — a listed backend is an intention, not an error.
  """
  unknown = set(raw_websearch) - {
      "policy",
      "backends",
      "searxng_url",
      "brightdata_zone",
      "max_results",
      "fetch_max_chars",
      "timeout_s",
      "max_unknown_apis",
      "max_searches_per_package",
      "max_searches_per_root",
      "cache_ttl_s",
      "requests_per_minute",
      "backend_urls",
  }
  if unknown:
    raise ConfigError(f"Unknown websearch fields: {sorted(unknown)!r} "
                      "(allowed: ['backends', 'backend_urls', 'brightdata_zone', "
                      "'cache_ttl_s', 'fetch_max_chars', 'max_results', "
                      "'max_searches_per_package', 'max_searches_per_root', "
                      "'max_unknown_apis', 'policy', 'requests_per_minute', "
                      "'searxng_url', 'timeout_s'])")
  policy = _as_str(raw_websearch.get("policy", "fallback"), "websearch.policy")
  if policy not in ("fallback", "never"):
    raise ConfigError("The websearch.policy must be 'fallback' or 'never', "
                      f"got {policy!r}")
  backends_raw = raw_websearch.get("backends", DEFAULTS["websearch"]["backends"])
  if isinstance(backends_raw, str):
    # env vars are strings: accept `AI_LIBRARIAN_WEBSEARCH__BACKENDS`
    # as a JSON array or a comma list, matching file config.
    backends_raw = _env_list_value(backends_raw)
  if not isinstance(backends_raw, list) or not all(
      isinstance(name, str) for name in backends_raw):
    raise ConfigError("The websearch.backends must be a list of strings")
  known_backends = {
      "tavily",
      "brave",
      "google",
      "serper",
      "serpapi",
      "brightdata",
      "searxng",
      "duckduckgo",
      "yahoo",
  }
  # Endpoint overrides relax the key requirement: a keyed backend
  # pointed at an auth-injecting proxy (tools/superproxy) does not
  # need the key in this process — the proxy holds it. A placeholder
  # key is sent; the proxy overwrites it.
  override_urls = raw_websearch.get("backend_urls") or {}
  if not isinstance(override_urls, dict):
    raise ConfigError("The websearch.backend_urls must be a table of "
                      "backend name -> full endpoint URL")
  resolved = []
  seen = set()
  missing_keys = []
  backend_keys = {}
  for name in backends_raw:
    backend_name = name.lower()
    if backend_name not in known_backends:
      raise ConfigError(f"The websearch.backends entry {name!r} is not a known backend "
                        f"(known: {sorted(known_backends)!r})")
    if backend_name in seen:
      continue
    seen.add(backend_name)
    key_env = _BACKEND_KEY_ENV.get(backend_name)
    if key_env and not environ.get(key_env):
      if backend_name in override_urls:
        backend_keys[backend_name] = ""
      else:
        missing_keys.append(f"{backend_name} (env {key_env})")
        continue
    else:
      if key_env:
        backend_keys[backend_name] = environ[key_env]
    resolved.append(backend_name)
  # Google Programmable Search needs its engine id alongside the key.
  if "google" in resolved:
    cse_id = environ.get("GOOGLE_CSE_ID")
    if not cse_id and "google" not in override_urls:
      raise ConfigError("GOOGLE_CSE_ID must be set when 'google' is in "
                        "websearch.backends (unless backend_urls override "
                        "google, e.g. via an auth-injecting proxy)")
    backend_keys["google_cse_id"] = cse_id or ""
  if not resolved:
    raise ConfigError("The websearch.backends resolved to no usable backend "
                      f"(missing keys: {missing_keys})")
  if "searxng" in resolved and not _as_str(raw_websearch.get("searxng_url", ""),
                                           "websearch.searxng_url"):
    raise ConfigError("The websearch.searxng_url is required when "
                      "'searxng' is in websearch.backends")
  backend_urls = raw_websearch.get("backend_urls") or {}
  if not isinstance(backend_urls, dict):
    raise ConfigError("The websearch.backend_urls must be a table of "
                      "backend name -> full endpoint URL")
  urls = {}
  for backend_name, url in sorted(override_urls.items()):
    if backend_name not in resolved:
      raise ConfigError(f"The websearch.backend_urls.{backend_name} names a "
                        "backend that is not configured")
    try:
      parts = urlsplit(url)
    except ValueError as exc:
      raise ConfigError(f"The websearch.backend_urls.{backend_name}: {exc}") from None
    if parts.scheme not in ("http", "https") or not parts.netloc:
      raise ConfigError(f"The websearch.backend_urls.{backend_name} must be an "
                        f"absolute http(s) URL with a host, got {url!r}")
    urls[backend_name] = url.rstrip("/")
  config.websearch = {
      "policy":
          policy,
      "backends":
          resolved,
      # Full endpoint URL overrides, taking precedence over the class
      # defaults; the websearch lane never re-reads the environment.
      "backend_urls":
          dict(urls),
      # Resolved API keys (values, not env names) so consumers never
      # re-read the environment; Google carries its engine id here too.
      "backend_keys":
          dict(backend_keys),
      # Bright Data needs a zone name alongside its key; empty when
      # unset (brightdata construction then fails loudly later, only
      # if actually reached in the chain). Env wins over the config
      # value, matching how every other secret resolves.
      "brightdata_zone":
          environ.get("BRIGHTDATA_ZONE") or _as_str(
              raw_websearch.get("brightdata_zone", ""), "websearch.brightdata_zone"),
      "searxng_url":
          _as_str(raw_websearch.get("searxng_url", ""), "websearch.searxng_url"),
      "max_results":
          _as_int(
              raw_websearch.get("max_results", DEFAULTS["websearch"]["max_results"]),
              "websearch.max_results"),
      "fetch_max_chars":
          _as_int(
              raw_websearch.get("fetch_max_chars",
                                DEFAULTS["websearch"]["fetch_max_chars"]),
              "websearch.fetch_max_chars"),
      "timeout_s":
          _as_float(raw_websearch.get("timeout_s", DEFAULTS["websearch"]["timeout_s"]),
                    "websearch.timeout_s"),
      "max_unknown_apis":
          _as_int(
              raw_websearch.get("max_unknown_apis",
                                DEFAULTS["websearch"]["max_unknown_apis"]),
              "websearch.max_unknown_apis"),
      # Per-API websearch budgets (per-API websearch change, git f3840de).
      # requests_per_minute is None = unlimited (the LLM rate-limiter
      # pattern); cache_ttl_s >= 0 with 0 = never expire.
      "max_searches_per_package":
          _as_int(
              raw_websearch.get("max_searches_per_package",
                                DEFAULTS["websearch"]["max_searches_per_package"]),
              "websearch.max_searches_per_package"),
      "max_searches_per_root":
          _as_int(
              raw_websearch.get("max_searches_per_root",
                                DEFAULTS["websearch"]["max_searches_per_root"]),
              "websearch.max_searches_per_root"),
      "cache_ttl_s":
          _as_int(
              raw_websearch.get("cache_ttl_s", DEFAULTS["websearch"]["cache_ttl_s"]),
              "websearch.cache_ttl_s"),
      "requests_per_minute":
          _as_int_or_none(
              raw_websearch.get("requests_per_minute",
                                DEFAULTS["websearch"]["requests_per_minute"]),
              "websearch.requests_per_minute"),
  }
  if missing_keys:
    logging.getLogger("ai_librarian.config").warning(
        "websearch backends dropped for missing API keys: %s", ", ".join(missing_keys))
  if config.websearch["max_searches_per_package"] <= 0:
    raise ConfigError("The websearch.max_searches_per_package must be positive")
  if config.websearch["max_searches_per_root"] <= 0:
    raise ConfigError("The websearch.max_searches_per_root must be positive")
  if config.websearch["cache_ttl_s"] < 0:
    raise ConfigError("The websearch.cache_ttl_s must be >= 0 (0 = never expire)")
  if (config.websearch["requests_per_minute"] is not None and
      config.websearch["requests_per_minute"] <= 0):
    raise ConfigError(
        "The websearch.requests_per_minute must be positive or null (unlimited)")
  return config.websearch


def load_config(path=None, environ=None, overrides=None):
  """Load configuration: defaults < file < env < explicit overrides.

  `path` selects a TOML/YAML file; `environ` defaults to `os.environ`;
  `overrides` is a raw nested dict (CLI flags) applied last.
  """
  environ = os.environ if environ is None else environ
  raw = copy.deepcopy(DEFAULTS)
  if path is not None:
    file_data = _read_config_file(path)
    if not isinstance(file_data, dict):
      raise ConfigError("Config root must be a mapping")
    _deep_merge(raw, file_data)
  _deep_merge(raw, _materialize_env_tree(_env_overrides_tree(environ)))
  if overrides:
    _deep_merge(raw, overrides)
  _validate_known_keys(raw)
  return _materialize(raw, environ)


def _parse_override_value(text):
  """VALUE half of a ``--config`` override: literal or raw string.

  ``ast.literal_eval`` accepts numbers, booleans, None, quoted
  strings, and containers; anything else falls back to the raw text,
  so ``--config websearch.policy=fallback`` works without quotes.
  """
  try:
    return ast.literal_eval(text)
  except (ValueError, SyntaxError):
    return text


def parse_config_override(spec):
  """Parse one ``CFG_PATH=VALUE`` override into (path keys, value).

  ``CFG_PATH`` is a dot-separated path into the parsed config tree:
  ``a.b.c=17`` means ``cfg["a"]["b"]["c"] = 17``. A ``/``-separated
  spec keeps dots literal, so variable names containing a dot stay
  addressable (``llm/indexer_llm.model=openrouter:x``).
  """
  if spec.count("=") < 1:
    raise ConfigError(f"Config override must be CFG_PATH=VALUE: {spec!r}")
  path_text, value_text = spec.split("=", 1)
  separator = "/" if "/" in path_text else "."
  keys = path_text.split(separator)
  for key in keys:
    if not key or key != key.strip():
      raise ConfigError(
          f"Config override path has an empty or padded segment: {spec!r}")
  return keys, _parse_override_value(value_text)


def overrides_from_specs(specs):
  """Nest ``CFG_PATH=VALUE`` specs into the overrides dict.

  Later specs win at merged keys (the specs are applied in order onto
  the nested tree). Feed the result to ``load_config(overrides=...)``.
  """
  overrides = {}
  for spec in specs:
    keys, value = parse_config_override(spec)
    node = overrides
    for key in keys[:-1]:
      node = node.setdefault(key, {})
      if not isinstance(node, dict):
        raise ConfigError(
            f"Config override path collides with a scalar: {'.'.join(keys)!r}")
    node[keys[-1]] = value
  return overrides
