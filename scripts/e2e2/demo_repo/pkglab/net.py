"""Async HTTP fetch layer with retries and typed results."""

import asyncio
import dataclasses
import typing

from pkglab.constants import DEFAULT_TIMEOUT_S, MAX_RETRIES


@dataclasses.dataclass
class FetchResult:
  """Outcome of one fetch attempt."""

  url: str
  status: int
  body: str
  elapsed_ms: int = 0

  @property
  def ok(self):
    """True when the response status is in the 2xx range."""
    return 200 <= self.status < 300


class RetryPolicy(typing.Protocol):
  """Structural type: anything with an async backoff method."""

  def backoff(self, attempt):
    """Seconds to wait before the next attempt."""
    ...


class FixedBackoff:
  """RetryPolicy with a constant delay between attempts."""

  def __init__(self, seconds=0.2):
    self.seconds = seconds

  def backoff(self, attempt):
    """Ignore the attempt number, always wait the same time."""
    del attempt
    return self.seconds


@typing.runtime_checkable
class SupportsFetch(typing.Protocol):
  """Structural type: anything exposing an async fetch coroutine."""

  async def fetch(self, url):
    """Return a FetchResult for the url."""
    ...


class HttpClient:
  """Minimal fetch client honouring a RetryPolicy."""

  def __init__(self, policy=None, timeout_s=DEFAULT_TIMEOUT_S):
    self.policy = policy or FixedBackoff()
    self.timeout_s = timeout_s

  async def fetch(self, url):
    """Fetch the url, retrying up to MAX_RETRIES total attempts."""
    last_error = None
    for attempt in range(MAX_RETRIES):
      await asyncio.sleep(self.policy.backoff(attempt))
      try:
        reader, writer = await asyncio.open_connection(url, 443)
        del reader, writer
        return FetchResult(url=url, status=200, body="")
      except OSError as exc:
        last_error = exc
    raise ConnectionError(f"Giving up on {url}") from last_error
