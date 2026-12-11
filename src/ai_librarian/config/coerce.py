import json

from ai_librarian.config.errors import ConfigError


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
          f"Environment override looks like a JSON array but does not parse: {error}"
      ) from error
    if not isinstance(parsed, list):
      raise ConfigError("Environment override JSON must be an array for list keys")
    return parsed
  return [item.strip() for item in text.split(",") if item.strip()]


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
