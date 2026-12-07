import ast

from ai_librarian.config.errors import ConfigError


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
