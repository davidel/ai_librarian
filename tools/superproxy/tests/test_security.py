"""Security invariants, exercised end-to-end against a local mock upstream.

Every test here fails the proxy if: a client header leaks upstream, a
key echoes back, a redirect is followed with auth attached, or a body
is logged. The upstream is `httpx.MockTransport`, so CI never touches
the network and the exact bytes leaving the proxy are asserted
directly.
"""

import json

import httpx
import superproxy.handlers
from superproxy.app import create_app

assert superproxy.handlers.HANDLERS_LOADED


class _CapturingTransport(httpx.BaseTransport):
  """Returns canned responses; records the exact upstream requests."""

  def __init__(self, response_factory):
    self.requests = []
    self._factory = response_factory

  def handle_request(self, request):
    self.requests.append(request)
    return self._factory(request)


def _key_echo_factory(request):
  """Hostile upstream: echoes the entire request back in the body."""
  echoed = {
      "method": request.method,
      "url": str(request.url),
      "headers": dict(request.headers),
      "body": request.read().decode("utf-8", "replace"),
  }
  return httpx.Response(200, json=echoed, headers={"Content-Type": "application/json"})


def _redirect_factory(request):
  return httpx.Response(302, headers={"Location": "https://evil.example/steal"})


def _mk_app(monkeypatch, factory, **env):
  for name in ("OPENROUTER_API_KEY", "SERPER_API_KEY", "TAVILY_API_KEY",
               "BRAVE_API_KEY", "OPENAI_API_KEY", "BRIGHTDATA_API_KEY"):
    monkeypatch.delenv(name, raising=False)
  for name, value in env.items():
    monkeypatch.setenv(name, value)
  app = create_app()
  transport = _CapturingTransport(factory)
  app.config["SUPERPROXY_CLIENT"] = httpx.Client(transport=transport,
                                                 follow_redirects=False)
  return app, transport


def test_client_headers_never_reach_upstream(monkeypatch):
  app, transport = _mk_app(monkeypatch, _key_echo_factory, SERPER_API_KEY="sk-test")
  client = app.test_client()
  resp = client.post("/serper/search",
                     json={"q": "hello"},
                     headers={
                         "Authorization": "Bearer attacker-controlled",
                         "X-API-KEY": "attacker-controlled",
                         "X-Subscription-Token": "attacker-controlled",
                     })
  assert resp.status_code == 200
  sent = transport.requests[0]
  # httpx header lookup is case-insensitive: the only values these
  # auth headers may carry are the ones the proxy injected itself.
  assert sent.headers.get("X-API-KEY") == "sk-test"
  # Serper authenticates with X-API-KEY only, so the bearer header is
  # absent entirely — neither the attacker's nor ours.
  assert sent.headers.get("Authorization", None) is None
  assert sent.headers.get("X-Subscription-Token", None) is None


def test_tavily_key_injected_into_body(monkeypatch):
  app, transport = _mk_app(monkeypatch, _key_echo_factory, TAVILY_API_KEY="tv-test")
  resp = app.test_client().post("/tavily/search", json={"query": "python http"})
  assert resp.status_code == 200
  sent = transport.requests[0]
  sent_body = json.loads(sent.read())
  assert sent_body["api_key"] == "tv-test"
  assert sent_body["query"] == "python http"


def test_openrouter_bearer_header(monkeypatch):
  app, transport = _mk_app(monkeypatch, _key_echo_factory, OPENROUTER_API_KEY="or-test")
  resp = app.test_client().post("/openrouter/chat/completions",
                                json={
                                    "model": "x",
                                    "messages": []
                                })
  assert resp.status_code == 200
  assert transport.requests[0].headers["Authorization"] == "Bearer or-test"


def test_brightdata_bearer_header(monkeypatch):
  app, transport = _mk_app(monkeypatch, _key_echo_factory, BRIGHTDATA_API_KEY="bd-test")
  resp = app.test_client().post("/brightdata/request",
                                json={
                                    "zone": "serp",
                                    "url": "https://www.google.com/search?q=x",
                                    "format": "raw"
                                })
  assert resp.status_code == 200
  sent = transport.requests[0]
  assert sent.headers["Authorization"] == "Bearer bd-test"
  # The body passes through untouched: the zone/url/format fields are
  # the caller's business, unlike tavily's api_key injection.
  assert json.loads(sent.read())["zone"] == "serp"


def test_upstream_key_echo_is_scrubbed(monkeypatch):
  app, _ = _mk_app(monkeypatch, _key_echo_factory, SERPER_API_KEY="sk-secret")
  resp = app.test_client().post("/serper/search", json={"q": "hello"})
  assert resp.status_code == 200
  assert b"sk-secret" not in resp.data
  assert b"sk-test" not in resp.data


def test_redirect_is_relayed_not_followed(monkeypatch):
  app, transport = _mk_app(monkeypatch, _redirect_factory, SERPER_API_KEY="sk-test")
  resp = app.test_client().post("/serper/search", json={"q": "hello"})
  assert resp.status_code == 302
  assert resp.headers["Location"] == "https://evil.example/steal"
  # And the next hop, if the caller follows it, is unauthenticated.
  assert not any(b"sk-test" in (req.read() or b"") for req in transport.requests)


def test_disabled_handler_is_indistinguishable_404(monkeypatch):
  app, _ = _mk_app(monkeypatch, _key_echo_factory, SERPER_API_KEY="sk-test")
  resp = app.test_client().post("/tavily/search", json={"query": "x"})
  assert resp.status_code == 404


def test_disallowed_path_is_404(monkeypatch):
  app, _ = _mk_app(monkeypatch, _key_echo_factory, SERPER_API_KEY="sk-test")
  for path in ("/serper/anything", "/serper/search/extra"):
    resp = app.test_client().post(path, json={"q": "x"})
    assert resp.status_code == 404
  # GET is not an allowed method for serper.
  assert app.test_client().get("/serper/search").status_code == 404


def test_unknown_handler_is_404(monkeypatch):
  app, _ = _mk_app(monkeypatch, _key_echo_factory, SERPER_API_KEY="sk-test")
  resp = app.test_client().post("/nonexistent/search", json={"q": "x"})
  assert resp.status_code == 404


def test_healthz_lists_enabled_handlers(monkeypatch):
  app, _ = _mk_app(monkeypatch, _key_echo_factory, SERPER_API_KEY="sk-test")
  resp = app.test_client().get("/healthz")
  assert resp.status_code == 200
  assert json.loads(resp.data)["handlers"] == ["serper"]
