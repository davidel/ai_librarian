"""HTTP transport seam for the websearch module.

Mirrors the LLM transport design: the seam is the *only* place that
touches the network; tests inject a scripted double. Production uses
`requests` with a fixed timeout and redirects OFF — callers that need
to follow redirects (fetch_url's SSRF guard re-checks every hop) do
it explicitly hop by hop.
"""

__all__ = [
    "HttpTransportError",
    "HttpTransport",
    "HttpResponse",
    "RequestsHttp",
]

_MAX_RESPONSE_BYTES = 2_000_000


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
