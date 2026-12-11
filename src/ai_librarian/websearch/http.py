"""HTTP transport seam for the websearch module.

Mirrors the LLM transport design: the seam is the *only* place that
touches the network; tests inject a scripted double. Production uses
`requests` with a fixed timeout and redirects OFF — callers that need
to follow redirects (fetch_url's SSRF guard re-checks every hop) do
it explicitly hop by hop.

Direct (key-less) HTTP talks to sites that filter bots by header
fingerprint, so the seam also ships `browser_headers()`: a randomized
modern User-Agent plus the Accept/Accept-Language fingerprint of a
real browser. Keyed provider APIs (Tavily, Serper, BrightData, ...)
identify by credential instead and should not use it.
"""
import random

from ai_librarian.config.env import env_value

__all__ = [
    "HttpTransportError",
    "HttpTransport",
    "HttpResponse",
    "RequestsHttp",
    "browser_headers",
    "BROWSER_USER_AGENTS",
]

# Hard cap on one response body; env-overridable for deployments
# whose upstreams need more (same import-time pattern as the WS_*
# knobs in config/defaults.py). Env only — deliberately no config
# key or constructor knob for this safety bound.
_MAX_RESPONSE_BYTES = env_value("WS_MAX_RESPONSE_BYTES", int, 2_000_000)

# Browser-ish headers with a randomized modern User-Agent.
#
# The keyless HTML scrapers and general-purpose page fetches answer
# selectively to real-browser UAs; a fixed default-UA request tends to
# draw anti-bot responses. The pool and companion headers mirror the
# field-proven recipe from the chatty project's fetch tool (six UAs
# across Windows/macOS Chrome/Firefox/Safari/Edge). Fingerprint
# surface mirrors a desktop browser: Accept with HTML and image
# types first, en-US language preference, keep-alive, and the
# HTTPS-upgrade hint modern browsers send on the first request.
BROWSER_USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:123.0)"
    " Gecko/20100101 Firefox/123.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"
    " (KHTML, like Gecko) Version/17.3 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36 Edg/122.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:123.0)"
    " Gecko/20100101 Firefox/123.0",
)


class _RotatingUserAgents:
  """Shuffled rotation over the UA pool.

  Random order, but every User-Agent appears exactly once per cycle:
  within len(pool) consecutive calls no UA repeats. This is strictly
  stronger than `random.choice` for the anti-ban goal (one UA never
  burns a whole workflow) and makes coverage deterministic enough for
  tests to assert full-pool coverage.
  """

  def __init__(self, pool):
    self._pool = tuple(pool)
    self._remaining = []

  def next(self):
    if not self._remaining:
      self._remaining = list(self._pool)
      random.shuffle(self._remaining)
    return self._remaining.pop()


#: Sanctioned module-level singleton: the User-Agent rotator is
#: process-wide
#: by design — shuffled rotation keeps no User-Agent repeating within
#: a cycle across all callers, which is the anti-ban property. It is
#: shared *deliberately*, so callers construct nothing and tests can
#: assert full-pool coverage. Uppercase per the global-naming rule.
_ROTATE_USER_AGENTS = _RotatingUserAgents(BROWSER_USER_AGENTS)


def browser_headers(accept="text/html,application/xhtml+xml,"
                    "application/xml;q=0.9,image/avif,image/webp,"
                    "image/apng,*/*;q=0.8"):
  """Headers for a direct key-less request that must look human.

  The User-Agent rotates in shuffled order (see ``_ROTATE_USER_AGENTS``).
  `accept` lets HTML/PDF/text fetchers negotiate content types while
  keeping the same browser fingerprint.
  """
  return {
      "User-Agent": _ROTATE_USER_AGENTS.next(),
      "Accept": accept,
      "Accept-Language": "en-US,en;q=0.9",
      "Connection": "keep-alive",
      "Upgrade-Insecure-Requests": "1",
  }


class HttpTransportError(RuntimeError):
  """Non-protocol network failure (DNS, timeout, connection reset)."""


class HttpResponse:
  """Status line, raw bytes, and normalized headers.

  Header keys are lowercased at construction so callers can look up
  `content-type` / `location` without case gymnastics; HTTP headers
  are case-insensitive by spec.
  """

  def __init__(self, status, headers, content):
    self.status = status
    self.headers = {key.lower(): value for key, value in headers.items()}
    self.content = content


class HttpTransport:
  """Abstract blocking HTTP transport, one request per call."""

  def request(self, method, url, *, headers=None, params=None, json_body=None):
    raise NotImplementedError


class RequestsHttp(HttpTransport):
  """Production transport over `requests`, redirects disabled."""

  def __init__(self, timeout_s=10.0):
    self._timeout_s = timeout_s

  def request(self, method, url, *, headers=None, params=None, json_body=None):
    try:
      import requests
    except ImportError as exc:  # pragma: no cover - hard dep, but stay loud
      raise HttpTransportError(f"Requests not importable: {exc}") from exc
    try:
      response = requests.request(method,
                                  url,
                                  headers=headers,
                                  params=params,
                                  json=json_body,
                                  timeout=self._timeout_s,
                                  allow_redirects=False,
                                  stream=False)
    except requests.RequestException as exc:
      raise HttpTransportError(str(exc)) from exc
    if len(response.content) > _MAX_RESPONSE_BYTES:
      raise HttpTransportError(
          f"Response from {url} exceeds {_MAX_RESPONSE_BYTES} bytes")
    return HttpResponse(response.status_code, dict(response.headers), response.content)
