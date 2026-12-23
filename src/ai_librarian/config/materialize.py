"""Materialization of the resolved config tables onto Config instances."""

import logging
import os
from urllib.parse import urlsplit

from ai_librarian.config.coerce import (
    _as_bool,
    _as_float,
    _as_int,
    _as_int_or_none,
    _as_str,
    _env_list_value,
)
from ai_librarian.config.defaults import DEFAULTS
from ai_librarian.config.errors import ConfigError
from ai_librarian.config.model import Config
from ai_librarian.config.profiles import (
    _load_provider_registry,
    _materialize_profile,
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
  _materialize_environment(raw.get("environment") or {}, config)
  _materialize_mcp(raw.get("mcp") or {}, config)
  return config


def _materialize_mcp(raw_mcp, config):
  """Fill `config.mcp` from the `[mcp]` section (or defaults).

  `transport` must be "stdio" or "http"; the remaining knobs only
  apply to the HTTP transport and are validated loosely here (the
  HTTP server surfaces bind/parse errors at startup anyway).
  """
  mcp_cfg = dict(DEFAULTS["mcp"])
  mcp_cfg.update(raw_mcp)
  if mcp_cfg["transport"] not in ("stdio", "http"):
    raise ConfigError(
        f"The mcp.transport must be 'stdio' or 'http'; got {mcp_cfg['transport']!r}")
  mcp_cfg["port"] = _as_int(mcp_cfg["port"], "mcp.port")
  if not 1 <= mcp_cfg["port"] <= 65535:
    raise ConfigError(f"The mcp.port must be in [1, 65535]; got {mcp_cfg['port']}")
  mcp_cfg["host"] = _as_str(mcp_cfg["host"], "mcp.host")
  mcp_cfg["path"] = _as_str(mcp_cfg["path"], "mcp.path")
  if not mcp_cfg["path"].startswith("/"):
    raise ConfigError(f"The mcp.path must start with '/'; got {mcp_cfg['path']!r}")
  mcp_cfg["stateless"] = _as_bool(mcp_cfg["stateless"], "mcp.stateless")
  config.mcp = mcp_cfg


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


_ENVIRONMENT_POLICIES = ("never", "manual", "auto")


def _materialize_environment(raw_environment, config):
  """Resolve the [environment] table onto the Config instance.

  `root` is the operator-chosen environment folder (empty = disabled);
  a relative root resolves against the working directory. Unknown keys
  are rejected with the allowed set named, matching the query table's
  strictness. `install_policy` gates whether discovered providers may
  be installed during a run: "never" (default) never installs,
  "manual" installs only operator-named providers, "auto" allows
  deterministic discovery (stages 1-2) to install. `build_policy`
  gates the build-based methods (currently cmake install) on top:
  same enum, default "never", because those run upstream build code.
  """
  allowed = frozenset(DEFAULTS["environment"])
  unknown = set(raw_environment) - allowed
  if unknown:
    raise ConfigError(f"Unknown environment fields: {sorted(unknown)!r} "
                      f"(allowed: {sorted(allowed)!r})")
  root = _as_str(raw_environment.get("root", ""), "environment.root").strip()
  config.environment_root = os.path.abspath(os.path.expanduser(root)) if root else ""
  policy = _as_str(raw_environment.get("install_policy", "never"),
                   "environment.install_policy")
  if policy not in _ENVIRONMENT_POLICIES:
    raise ConfigError(f"The environment.install_policy must be one of "
                      f"{sorted(_ENVIRONMENT_POLICIES)!r}, got {policy!r}")
  config.environment_policy = policy
  build_policy = _as_str(raw_environment.get("build_policy", "never"),
                         "environment.build_policy")
  if build_policy not in _ENVIRONMENT_POLICIES:
    raise ConfigError(f"The environment.build_policy must be one of "
                      f"{sorted(_ENVIRONMENT_POLICIES)!r}, got {build_policy!r}")
  config.environment_build_policy = build_policy
  providers = raw_environment.get("providers", [])
  if not isinstance(providers, list):
    raise ConfigError("The environment.providers must be a list of "
                      "{method, name, url?} dicts")
  for entry in providers:
    if not isinstance(entry, dict) or "method" not in entry or "name" not in entry:
      raise ConfigError("Each environment.providers entry must be a dict "
                        "with method and name keys")
    if entry["method"] not in ("git", "deb", "rpm", "wheel", "cmake"):
      raise ConfigError(f"The environment.providers method must be one of "
                        f"['cmake', 'deb', 'git', 'rpm', 'wheel'], "
                        f"got {entry['method']!r}")
  config.environment_providers = [dict(entry) for entry in providers]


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
  # pointed at an auth-injecting proxy (the superproxy package) does not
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
