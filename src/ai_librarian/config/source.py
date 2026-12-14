"""Config file discovery/read, deep merge, and env-override tree building."""

import yaml

from ai_librarian.config.defaults import (
    EMBEDDING_LANE_FIELDS,
    ENV_PREFIX,
    PROFILE_FIELDS,
    TOP_LEVEL_FIELDS,
)
from ai_librarian.config.errors import ConfigError


def _read_config_file(path):
  """Load a TOML/YAML/JSON config file into a dict.

  JSON is a subset of YAML, so ``.json`` files go through the same
  ``yaml.safe_load`` path as ``.yaml``/``.yml``.
  """
  with open(path) as handle:
    text = handle.read()
  if path.endswith((".yaml", ".yml", ".json")):
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
      raise ConfigError("Config root must be a mapping")
    return data
  import tomllib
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
