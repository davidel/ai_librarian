"""Provider registry loading and model-stack / embedding-lane resolution."""

from ai_librarian.config.coerce import _as_float, _as_int, _as_str, _require
from ai_librarian.config.defaults import (
    EMBEDDING_LANE_FIELDS,
    LLM_BASE_URL,
    LLM_MAX_CONCURRENCY,
    LLM_TIMEOUT_S,
    PROVIDER_FIELDS,
)
from ai_librarian.config.errors import ConfigError
from ai_librarian.config.model import LlmProfile, ModelStackEntry, ProviderSpec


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
