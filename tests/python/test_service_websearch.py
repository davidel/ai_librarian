"""Tests for `websearch_services` (6.6 slice 1).

The factory must assemble exactly the configured backend chain over
one shared transport, degrade to `(None, None)` under policy=never,
and bind `fetch_url` to the configured character budget. All keys come
from `config.websearch["backend_keys"]` (resolved at materialization
time) — the factory itself never touches the environment.
"""

import pytest

from ai_librarian.config.loader import load_config
from ai_librarian.service import websearch_services
from ai_librarian.websearch.search import (
    DuckDuckGoSearch,
    GoogleCustomSearch,
    TavilySearch,
    WebSearch,
    YahooSearch,
)


def test_policy_never_returns_none_pair():
  config = load_config(environ={}, overrides={"websearch": {"policy": "never"}})
  assert websearch_services(config) == (None, None)


def test_default_chain_builds_keyless_backends():
  config = load_config(environ={})
  searcher, fetch = websearch_services(config)
  assert isinstance(searcher, WebSearch)
  assert [type(backend) for backend in searcher._backends
         ] == [DuckDuckGoSearch, YahooSearch]
  assert callable(fetch)


def test_chain_order_and_types_follow_config():
  config = load_config(environ={
      "TAVILY_API_KEY": "k1",
      "GOOGLE_API_KEY": "g1",
      "GOOGLE_CSE_ID": "cx1",
  },
                       overrides={
                           "websearch": {
                               "backends": ["duckduckgo", "tavily", "google", "yahoo"]
                           }
                       })
  searcher, _ = websearch_services(config)
  chain = searcher._backends
  assert [type(backend) for backend in chain
         ] == [DuckDuckGoSearch, TavilySearch, GoogleCustomSearch, YahooSearch]


def test_all_chain_backends_share_one_http_transport(monkeypatch):
  from ai_librarian.websearch.http import RequestsHttp
  config = load_config(environ={},
                       overrides={"websearch": {
                           "backends": ["duckduckgo", "yahoo"]
                       }})
  searcher, _ = websearch_services(config)
  transports = {id(backend._http) for backend in searcher._backends}
  assert len(transports) == 1
  assert isinstance(searcher._backends[0]._http, RequestsHttp)


def test_fetch_closure_binds_max_chars(monkeypatch):
  captured = {}

  def fake_fetch_url(http, url, max_chars=24000):
    captured["max_chars"] = max_chars
    captured["http"] = http
    return "text"

  monkeypatch.setattr("ai_librarian.service.fetch_url", fake_fetch_url)
  config = load_config(
      environ={},
      overrides={"websearch": {
          "backends": ["duckduckgo"],
          "fetch_max_chars": 1234
      }})
  _, fetch = websearch_services(config)
  assert fetch("http://example.com") == "text"
  assert captured["max_chars"] == 1234


def test_brightdata_endpoint_follows_backend_urls():
  """N-16: the documented superproxy override must reach the backend."""
  config = load_config(environ={"BRIGHTDATA_API_KEY": "bk"},
                       overrides={
                           "websearch": {
                               "backends": ["brightdata"],
                               "backend_urls": {
                                   "brightdata": "https://superproxy.example/request"
                               },
                           }
                       })
  searcher, _ = websearch_services(config)
  brightdata = searcher._backends[0]
  assert brightdata._endpoint == "https://superproxy.example/request"


def test_keyed_backend_without_resolved_key_is_loud():
  """Backend listed, key not in backend_keys (bypassing load_config's
  drop-with-warning) — the factory must not build a half-configured
  backend silently."""
  config = load_config(environ={},
                       overrides={"websearch": {
                           "backends": ["duckduckgo"]
                       }})
  config.websearch["backends"].append("brave")
  with pytest.raises(KeyError):
    websearch_services(config)
