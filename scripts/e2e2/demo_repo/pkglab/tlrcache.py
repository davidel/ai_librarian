"""Expiring in-process cache with second-granularity TTLs."""

import time

DEFAULT_TTL_S = 60.0


def get(cache, key, ttl=DEFAULT_TTL_S, factory=None):
  """Return the cached value for `key` if younger than `ttl` seconds.

  Stale entries are dropped; a missing or dropped entry calls
  `factory(key)` (when given) and stores the result before returning it.
  """
  now = time.monotonic()
  entry = cache.get(key)
  if entry is not None and now - entry[0] <= ttl:
    return entry[1]
  if entry is not None:
    cache.pop(key, None)
  value = factory(key) if factory else None
  if value is not None:
    cache[key] = (now, value)
  return value
