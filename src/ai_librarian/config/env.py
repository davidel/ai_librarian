"""Environment-variable readers for the import-time default layer."""

import os

from ai_librarian.config.errors import ConfigError


def env_value(name, dtype, defval):
  """Import-time default resolved from `os.environ`; '' means unset.

  `dtype` is any callable that builds a value from a string (`int`,
  `float`, `str`, ...) — one reader covers every scalar type. Malformed
  values fail loudly at import: a silently ignored env var would send
  a mis-tuned deployment down an invisible path.
  """
  raw = os.getenv(name, "")
  if raw == "":
    return defval
  try:
    return dtype(raw)
  except (ValueError, TypeError):
    raise ConfigError(f"Invalid {dtype.__name__} for {name}: {raw!r}") from None
