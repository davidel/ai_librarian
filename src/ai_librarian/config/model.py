"""Config dataclasses: LlmProfile, ModelStackEntry, ProviderSpec, Config."""

from collections import namedtuple
from types import SimpleNamespace

from ai_librarian.config.coerce import _as_float, _as_int, _as_str, _require
from ai_librarian.config.defaults import (
    DEFAULTS,
    EMBEDDING_DIMENSION,
    LLM_BASE_URL,
    LLM_JSON_RETRY_ROUNDS,
    LLM_MAX_CONCURRENCY,
    LLM_MAX_TOOL_ROUNDS,
    LLM_TIMEOUT_S,
)
from ai_librarian.config.errors import ConfigError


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

    self.auto_index_max_packages = 5
    self.max_summary_chars = DEFAULTS["max_summary_chars"]
    self.max_context_lines = DEFAULTS["max_context_lines"]
    # Sections are SimpleNamespace objects: uniform attribute access
    # (config.indexer.max_workers), mutable, no annotations/dataclasses.
    self.query = SimpleNamespace(**DEFAULTS["query"])
    self.indexer = SimpleNamespace(**DEFAULTS["indexer"])
    self.mcp = SimpleNamespace(**DEFAULTS["mcp"])
    self.websearch = SimpleNamespace(
        policy=DEFAULTS["websearch"]["policy"],
        backends=list(DEFAULTS["websearch"]["backends"]),
        backend_keys={},
        backend_urls={},
        brightdata_zone="",
        searxng_url="",
        max_results=DEFAULTS["websearch"]["max_results"],
        fetch_max_chars=DEFAULTS["websearch"]["fetch_max_chars"],
        timeout_s=DEFAULTS["websearch"]["timeout_s"],
        max_unknown_apis=DEFAULTS["websearch"]["max_unknown_apis"],
        max_searches_per_package=DEFAULTS["websearch"]["max_searches_per_package"],
        max_searches_per_root=DEFAULTS["websearch"]["max_searches_per_root"],
        cache_ttl_s=DEFAULTS["websearch"]["cache_ttl_s"],
        requests_per_minute=DEFAULTS["websearch"]["requests_per_minute"],
    )
    # Environment folder for missing dependencies (Part B); empty root =
    # disabled. Populated by `_materialize_environment`.
    self.environment_root = ""
    self.environment_policy = DEFAULTS["environment"]["install_policy"]
    self.environment_build_policy = DEFAULTS["environment"]["build_policy"]
    self.environment_providers = []

  def llm_profile(self, name):
    profile = self.profiles.get(name)
    if profile is None:
      raise ConfigError(
          f"Unknown LLM profile {name!r} (have: {sorted(self.profiles)!r})")
    return profile
