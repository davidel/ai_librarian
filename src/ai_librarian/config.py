"""Multi-profile configuration (plan §5.1).

Precedence: CLI Flags > Environment Variables (`AI_LIBRARIAN_*`) >
TOML/YAML Config File > Built-in Defaults.

Environment variables map to config paths with `__` separators, e.g.
`AI_LIBRARIAN_LLM__INDEXER_LLM__MODEL=openrouter:z-ai/glm-5.3-flash:floor`
or `AI_LIBRARIAN_INDEX_STORE_URI=sqlite:///tmp/index.db`. Values are
strings; numeric/boolean fields are coerced at materialization time.
"""

import copy
import os
from collections import namedtuple

import yaml

__all__ = [
    "ConfigError",
    "Config",
    "LlmProfile",
    "ModelStackEntry",
    "ProviderSpec",
    "load_config",
]

DEFAULT_BASE_URL = "http://localhost:11434/v1"
DEFAULT_MODEL = "llama3.1:8b"
DEFAULT_REQUESTS_PER_MINUTE = 60.0
DEFAULT_MAX_CONCURRENCY = 4
DEFAULT_TIMEOUT_S = 120.0
DEFAULT_EMBEDDING_DIMENSION = 768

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
    "embedding",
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
)

DEFAULTS = {
    "providers": {},
    "llm": {
        "indexer_llm": {
            "model": DEFAULT_MODEL,
            "base_url": DEFAULT_BASE_URL,
        },
        "query_llm": {
            "model": DEFAULT_MODEL,
            "base_url": DEFAULT_BASE_URL,
        },
    },
    "index_store_uri": "sqlite://~/.ai_librarian/index.db",
    "source_lookup_paths": [],
    "snapshot_cache": True,
    "lookup_paths": {
        "symbol": "auto",
        "package": "auto"
    },
    "auto_index_max_packages": 5,
}


class ConfigError(ValueError):
  """Raised for malformed configuration (file, env, or override)."""


def _as_bool(value, name):
  if isinstance(value, bool):
    return value
  if isinstance(value, str):
    low = value.strip().lower()
    if low in ("1", "true", "yes", "on"):
      return True
    if low in ("0", "false", "no", "off", ""):
      return False
  raise ConfigError(f"invalid boolean for {name}: {value!r}")


def _as_float(value, name):
  if isinstance(value, bool):
    raise ConfigError(f"{name} must be a number")
  if isinstance(value, (int, float)):
    return float(value)
  if isinstance(value, str):
    try:
      return float(value)
    except ValueError:
      pass
  raise ConfigError(f"{name} must be a number, got {value!r}")


def _as_int(value, name):
  if isinstance(value, bool):
    raise ConfigError(f"{name} must be an integer")
  if isinstance(value, int):
    return int(value)
  if isinstance(value, float) and value.is_integer():
    return int(value)
  if isinstance(value, str):
    try:
      return int(value)
    except ValueError:
      pass
  raise ConfigError(f"{name} must be an integer, got {value!r}")


def _as_str(value, name):
  if not isinstance(value, str):
    raise ConfigError(f"{name} must be a string, got {value!r}")
  return value


def _require(name, value):
  if value is None or value == "":
    raise ConfigError(f"{name} is required")
  return value


def key_path(path):
  """Human-readable dotted name for an env-style config path."""
  return "__".join(str(p) for p in path)


class LlmProfile:
  """One named LLM endpoint definition with a resolved model stack (§5.1).

  `model` keeps the raw (possibly stacked) string for display; `stack`
  holds one resolved `ModelStackEntry` per comma-separated element in
  tried-left-to-right order.
  """

  def __init__(self,
               name,
               model,
               stack,
               base_url=DEFAULT_BASE_URL,
               api_key=None,
               temperature=None,
               max_tokens=None,
               requests_per_minute=None,
               max_concurrency=None,
               timeout_s=None,
               embedding=None):
    self.name = name
    self.model = _require("model", _as_str(model, "model"))
    self.stack = list(stack)
    self.base_url = _as_str(base_url, "base_url")
    self.api_key = api_key
    self.temperature = (None if temperature is None else _as_float(
        temperature, "temperature"))
    self.max_tokens = (None if max_tokens is None else _as_int(
        max_tokens, "max_tokens"))
    self.requests_per_minute = (DEFAULT_REQUESTS_PER_MINUTE
                                if requests_per_minute is None else _as_float(
                                    requests_per_minute, "requests_per_minute"))
    self.max_concurrency = (DEFAULT_MAX_CONCURRENCY if max_concurrency is None else
                            _as_int(max_concurrency, "max_concurrency"))
    self.timeout_s = (DEFAULT_TIMEOUT_S if timeout_s is None else _as_float(
        timeout_s, "timeout_s"))
    self.embedding = dict(embedding or {})

  @property
  def embedding_dimension(self):
    raw = self.embedding.get("dimension", DEFAULT_EMBEDDING_DIMENSION)
    return _as_int(raw, "embedding.dimension")

  def to_dict(self):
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
        "embedding": dict(self.embedding),
    }

  def redacted_dict(self):
    raw = self.to_dict()
    raw["api_key"] = "***" if raw["api_key"] else None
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
    ],
)


class ModelStackEntry(ModelStackEntryBase):
  """One resolved element of a profile's model stack (§5.1).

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
  """`[providers.<name>]` registry entry (§5.1). Read-only record."""
  pass


class Config:
  """Resolved runtime configuration."""

  def __init__(self):
    self.providers = {}
    self.profiles = {}
    self.index_store_uri = DEFAULTS["index_store_uri"]
    self.source_lookup_paths = []
    self.snapshot_cache = True
    self.lookup_paths = {"symbol": "auto", "package": "auto"}
    self.auto_index_max_packages = 5

  def llm_profile(self, name):
    profile = self.profiles.get(name)
    if profile is None:
      raise ConfigError(
          f"unknown LLM profile {name!r} (have: {sorted(self.profiles)!r})")
    return profile


def _env_api_key(api_key_env, environ):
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
  """
  if raw_value is None:
    raise ConfigError(f"{name} is required")
  if not isinstance(raw_value, str):
    raise ConfigError(f"{name} must be a string, got {raw_value!r}")
  entries = []
  for part in raw_value.split(","):
    part = part.strip()
    if not part:
      raise ConfigError(f"empty model stack entry in {name}: {raw_value!r}")
    head, sep, rest = part.partition(":")
    if sep and head in providers:
      entries.append({"raw": part, "provider": head, "model": rest})
      continue
    if sep and part.count(":") >= 2:
      raise ConfigError(
          f"unknown provider {head!r} in {name} {part!r} (registered: {sorted(providers)!r}); bare model"
          " strings must not contain a provider prefix")
    entries.append({"raw": part, "provider": None, "model": part})
  return entries


def _load_provider_registry(raw_providers):
  providers = {}
  for name, raw in (raw_providers or {}).items():
    if not isinstance(raw, dict):
      raise ConfigError(f"providers.{name} must be a table")
    unknown = set(raw) - set(PROVIDER_FIELDS)
    if unknown:
      raise ConfigError(
          f"unknown providers.{name} fields: {sorted(unknown)!r} (allowed: {list(PROVIDER_FIELDS)!r})"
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
  with open(path) as handle:
    text = handle.read()
  if path.endswith((".yaml", ".yml")):
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
      raise ConfigError("config root must be a mapping")
    return data
  try:
    import tomllib
  except ImportError:  # pragma: no cover - py<3.11 fallback
    import tomli as tomllib
  return tomllib.loads(text)


def _deep_merge(base, overlay):
  for key, value in overlay.items():
    if isinstance(value, dict) and isinstance(base.get(key), dict):
      _deep_merge(base[key], value)
    else:
      base[key] = value


def _env_overrides_tree(environ):
  tree = {}
  for key in sorted(environ):
    if not key.startswith(ENV_PREFIX) or key == "AI_LIBRARIAN_CONFIG":
      continue
    path = [p.lower() for p in key[len(ENV_PREFIX):].split("__")]
    if any(not p for p in path):
      raise ConfigError(f"malformed environment key {key!r}")
    node = tree
    for segment in path:
      node = node.setdefault(segment, {})
    node["__value__"] = environ[key]
  return tree


def _materialize_env_tree(tree):
  out = {}
  for key, value in tree.items():
    if key == "__value__":
      out[key] = value
      continue
    child = _materialize_env_tree(value)
    out[key] = child.get("__value__", child)
  return out


def _validate_known_keys(raw):
  unknown_top = set(raw) - set(TOP_LEVEL_FIELDS)
  if unknown_top:
    raise ConfigError(
        f"unknown config fields: {sorted(unknown_top)!r} (allowed: {list(TOP_LEVEL_FIELDS)!r})"
    )
  for profile_name, profile_raw in raw.get("llm", {}).items():
    if not isinstance(profile_raw, dict):
      raise ConfigError(f"llm.{profile_name} must be a table")
    unknown = set(profile_raw) - set(PROFILE_FIELDS)
    if unknown:
      raise ConfigError(
          f"unknown llm.{profile_name} fields: {sorted(unknown)!r} (allowed: {list(PROFILE_FIELDS)!r})"
      )


def _materialize_profile(name, raw, providers, environ):
  entries_meta = _parse_stack(raw.get("model"), f"llm.{name}.model", providers)
  profile_rpm = (DEFAULT_REQUESTS_PER_MINUTE
                 if raw.get("requests_per_minute") is None else _as_float(
                     raw["requests_per_minute"], f"llm.{name}.requests_per_minute"))
  profile_timeout = (DEFAULT_TIMEOUT_S if raw.get("timeout_s") is None else _as_float(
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
          ))
    else:
      stack.append(
          ModelStackEntry(
              raw=meta["raw"],
              provider=None,
              model=meta["model"],
              base_url=raw.get("base_url", DEFAULT_BASE_URL),
              api_key=raw.get("api_key"),
              requests_per_minute=profile_rpm,
              timeout_s=profile_timeout,
          ))
  return LlmProfile(
      name=name,
      model=raw.get("model"),
      stack=stack,
      base_url=stack[0].base_url,
      api_key=stack[0].api_key,
      temperature=raw.get("temperature"),
      max_tokens=raw.get("max_tokens"),
      requests_per_minute=profile_rpm,
      max_concurrency=(DEFAULT_MAX_CONCURRENCY
                       if raw.get("max_concurrency") is None else _as_int(
                           raw["max_concurrency"], f"llm.{name}.max_concurrency")),
      timeout_s=profile_timeout,
      embedding=raw.get("embedding"),
  )


def _materialize(raw, environ):
  config = Config()
  config.providers = _load_provider_registry(raw.get("providers"))
  raw_llm = raw.get("llm", {})
  for profile_name, profile_raw in raw_llm.items():
    config.profiles[profile_name] = _materialize_profile(profile_name, profile_raw,
                                                         config.providers, environ)
  config.index_store_uri = _as_str(raw["index_store_uri"], "index_store_uri")
  paths = raw.get("source_lookup_paths", [])
  if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
    raise ConfigError("source_lookup_paths must be a list of strings")
  config.source_lookup_paths = list(paths)
  config.snapshot_cache = _as_bool(raw.get("snapshot_cache", True), "snapshot_cache")
  lookup = raw.get("lookup_paths", {})
  if not isinstance(lookup, dict):
    raise ConfigError("lookup_paths must be a table")
  for key in ("symbol", "package"):
    value = lookup.get(key, "auto")
    if value not in ("auto", "first_match", "ask"):
      raise ConfigError(f"lookup_paths.{key} must be one of 'auto', "
                        "'first_match', 'ask'")
    config.lookup_paths[key] = value
  config.auto_index_max_packages = _as_int(raw.get("auto_index_max_packages", 5),
                                           "auto_index_max_packages")
  return config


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
      raise ConfigError("config root must be a mapping")
    _deep_merge(raw, file_data)
  _deep_merge(raw, _materialize_env_tree(_env_overrides_tree(environ)))
  if overrides:
    _deep_merge(raw, overrides)
  _validate_known_keys(raw)
  return _materialize(raw, environ)
