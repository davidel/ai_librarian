"""Handler contract for superproxy routes.

A handler owns one upstream provider: the upstream base URL, the
auth-injection strategy, the exact request paths it may serve, and its
timeouts. Handlers are sync and deliberately tiny: everything they
add to a request comes from the proxy's own environment, and nothing
from the client's request — except the body and the upstream path —
reaches the upstream.
"""


class Handler:
  """Base class. Subclasses set the class attributes; header-based
  providers need nothing else, body-injecting ones override
  ``transform_body``."""

  NAME = ""
  UPSTREAM = ""
  AUTH_ENV = ""
  # (path, allowed methods) pairs; exact path match only.
  ALLOWED = ()
  # (connect, read) seconds. LLM handlers need a long read budget.
  # SUPERPROXY_{CONNECT,READ}_TIMEOUT_S override the two slots for
  # every handler at relay time (see app._upstream_timeout).
  TIMEOUT = (10.0, 30.0)

  def __init__(self, env):
    self._key = env.get(self.AUTH_ENV, "").strip()

  def enabled(self):
    return bool(self._key)

  def key_bytes(self):
    """The key as bytes, for response scrubbing. Empty if disabled."""
    return self._key.encode("utf-8") if self._key else b""

  def disabled_reason(self):
    if self._key:
      return ""
    return f"missing env {self.AUTH_ENV}"

  def allows(self, path, method):
    """Exact path match against ALLOWED; anything else is 404."""
    return any(path == prefix and method in methods for prefix, methods in self.ALLOWED)

  def auth_headers(self):
    """Headers carrying the key. Default: bearer authorization."""
    return {"Authorization": f"Bearer {self._key}"}

  def transform_body(self, body, content_type):
    """Optional body rewrite before forwarding.

    Returns (extra headers, content override). The default forwards
    the client body untouched.
    """
    return {}, None

  def build_upstream_request(self, method, path, body, content_type):
    """Full upstream request: (method, url, headers, content).

    `path` is relative to the handler's upstream base URL, delivered
    by the app without a leading slash; any leading slashes are
    stripped here so both call styles resolve identically.

    Client-supplied headers are never forwarded; only the injected
    auth headers plus content negotiation built here go out.
    """
    path = path.lstrip("/")
    headers = {"Accept": "application/json"}
    headers.update(self.auth_headers())
    extra, content_override = self.transform_body(body, content_type)
    headers.update(extra)
    if body is not None and "Content-Type" not in headers:
      headers["Content-Type"] = content_type or "application/octet-stream"
    content = content_override if content_override is not None else body
    return method, f"{self.UPSTREAM}/{path}", headers, content
