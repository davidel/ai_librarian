"""Function decorators used across pkglab."""

import functools
import time


def retry(times=3, delay=0.1):
  """Decorator: retry a flaky call up to `times` attempts."""

  def wrapper(func):

    @functools.wraps(func)
    def inner(*args, **kwargs):
      last_error = None
      for attempt in range(times):
        try:
          return func(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
          last_error = exc
          time.sleep(delay * (attempt + 1))
      raise RuntimeError(f"Retry exhausted after {times} attempts") from last_error

    return inner

  return wrapper


def memoize(func):
  """Decorator: cache results in a dict keyed by the argument tuple."""
  cache = {}

  @functools.wraps(func)
  def inner(*args):
    if args not in cache:
      cache[args] = func(*args)
    return cache[args]

  inner.cache_clear = cache.clear
  return inner
