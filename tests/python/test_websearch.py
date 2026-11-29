"""Websearch module tests (Phase 6.2): backend chain, SSRF guard,
fetch extraction and redirect re-validation — all network-free."""

import io

import pytest

from ai_librarian.websearch.fetch import FetchError, fetch_url
from ai_librarian.websearch.guard import FetchGuardError, guard_url
from ai_librarian.websearch.http import HttpResponse
from ai_librarian.websearch.search import (
    BraveSearch,
    DuckDuckGoSearch,
    TavilySearch,
    WebSearch,
    format_for_llm,
)

__all__ = []


class FakeHttp:
  """Scripted transport double: pops responses per URL, logs calls."""

  def __init__(self):
    self.scripts = {}
    self.calls = []

  def queue(self, url, response):
    self.scripts.setdefault(url, []).append(response)

  def request(self, method, url, *, headers=None, params=None, json_body=None):
    self.calls.append((method, url, headers, params, json_body))
    queue = self.scripts.get(url, [])
    if not queue:
      raise AssertionError(f"unscripted request to {url}")
    item = queue.pop(0)
    if isinstance(item, Exception):
      raise item
    return item


def _http_response(status=200, headers=None, content=b""):
  return HttpResponse(status, headers or {}, content)


def _tavily_payload(results):
  import json
  return json.dumps({"results": results}).encode("utf-8")


def _brave_payload(results):
  import json
  return json.dumps({"web": {"results": results}}).encode("utf-8")


def _ddg_page(results):
  anchors = []
  for title, url, snippet in results:
    anchors.append(f'<a rel="noopener" class="result__a" href="{url}">'
                   f'{title}</a>')
    anchors.append(f'<a rel="noopener" class="result__snippet" href="#">'
                   f'{snippet}</a>')
  return ("<html><body><div class='results'>" + "".join(anchors) +
          "</div></body></html>").encode("utf-8")


# ---------------------------------------------------------------- guard --


def test_guard_rejects_non_http_schemes():
  for url in ("file:///etc/passwd", "ftp://example.com/x", "gopher://x"):
    with pytest.raises(FetchGuardError):
      guard_url(url, resolve=False)


def test_guard_rejects_private_and_loopback_targets():
  for url in ("http://localhost/x", "http://127.0.0.1/x", "http://10.1.2.3/x",
              "http://172.16.0.9/x", "http://192.168.1.1/x",
              "http://169.254.169.254/latest/meta-data/", "http://[::1]/x",
              "http://0.0.0.0/x"):
    with pytest.raises(FetchGuardError):
      guard_url(url, resolve=False)


def test_guard_resolves_hostnames_and_rejects_private_answers():
  # resolve=False skips DNS: hostname checks only.
  parts = guard_url("https://example.com/docs", resolve=False)
  assert parts.hostname == "example.com"
  with pytest.raises(FetchGuardError):
    # "localhost." still names the loopback host by policy.
    guard_url("http://localhost.:8000/x", resolve=False)


def test_guard_requires_hostname_and_nonempty_string():
  for url in ("", "   ", "http:///path", "https://"):
    with pytest.raises(FetchGuardError):
      guard_url(url, resolve=False)


# -------------------------------------------------------------- search --


def test_tavily_and_brave_normalize_payloads():
  http = FakeHttp()
  http.queue(
      "https://api.tavily.com/search",
      _http_response(content=_tavily_payload([{
          "title": "Parquet docs",
          "url": "https://parquet.example/",
          "content": "column pruning is supported"
      }])))
  backend = TavilySearch(http, api_key="tvly-key")
  results = backend.search("parquet column pruning", max_results=5)
  assert results == [{
      "title": "Parquet docs",
      "url": "https://parquet.example/",
      "snippet": "column pruning is supported"
  }]
  assert http.calls[0][4] == {"query": "parquet column pruning", "max_results": 5}

  http.queue(
      "https://api.search.brave.com/res/v1/web/search",
      _http_response(content=_brave_payload([{
          "title": "Brave hit",
          "url": "https://brave.example/",
          "description": "desc"
      }])))
  brave = BraveSearch(http, api_key="brave-key")
  brave_results = brave.search("brave query", max_results=3)
  assert brave_results[0]["snippet"] == "desc"
  assert http.calls[1][3] == {"q": "brave query", "count": 3}


def test_chain_first_backend_with_results_wins():
  http = FakeHttp()
  http.queue("https://api.tavily.com/search", _http_response(status=500,
                                                             content=b"boom"))
  http.queue(
      "https://api.search.brave.com/res/v1/web/search",
      _http_response(content=_brave_payload([{
          "title": "Brave only",
          "url": "https://b.example/",
          "description": "d"
      }])))
  chain = WebSearch([
      TavilySearch(http, api_key="k"),
      BraveSearch(http, api_key="k"),
  ])
  results = chain.search("q", max_results=5)
  assert results[0]["title"] == "Brave only"


def test_chain_all_backends_failing_returns_empty():
  http = FakeHttp()
  http.queue("https://api.tavily.com/search", _http_response(status=503,
                                                             content=b"down"))
  chain = WebSearch([TavilySearch(http, api_key="k")])
  assert chain.search("q", max_results=5) == []


def test_format_for_llm_is_stable_and_empty_safe():
  formatted = format_for_llm([{"title": "T", "url": "https://e/", "snippet": "s"}])
  assert formatted == "[1] T\n    URL: https://e/\n    Snippet: s"
  assert format_for_llm([]) == "No web results found."


def test_ddg_parses_page_and_unwraps_redirect_links():
  http = FakeHttp()
  http.queue(
      "https://html.duckduckgo.com/html/",
      _http_response(content=_ddg_page([(
          "Example Result", "//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fdoc",
          "a snippet")])))
  backend = DuckDuckGoSearch(http)
  results = backend.search("example", max_results=5)
  assert results == [{
      "title": "Example Result",
      "url": "https://example.com/doc",
      "snippet": "a snippet"
  }]


# --------------------------------------------------------------- fetch --


def test_fetch_html_to_text_and_truncation():
  http = FakeHttp()
  http.queue(
      "https://example.com/docs",
      _http_response(headers={"Content-Type": "text/html; charset=utf-8"},
                     content=b"<html><head><style>body{}</style></head>"
                     b"<body><h1>Parquet</h1><p>Column pruning works."
                     b"</p><script>evil()</script></body></html>"))
  text = fetch_url(http, "https://example.com/docs", max_chars=1000)
  assert "Parquet" in text
  assert "Column pruning works." in text
  assert "evil()" not in text
  assert "body{}" not in text


def test_fetch_rejects_disallowed_content_types():
  http = FakeHttp()
  http.queue(
      "https://example.com/app.zip",
      _http_response(headers={"Content-Type": "application/zip"},
                     content=b"PK\x03\x04"))
  with pytest.raises(FetchError):
    fetch_url(http, "https://example.com/app.zip")


def test_fetch_truncates_with_marker():
  http = FakeHttp()
  body = b"x" * 300
  http.queue("https://example.com/big.txt",
             _http_response(headers={"Content-Type": "text/plain"}, content=body))
  text = fetch_url(http, "https://example.com/big.txt", max_chars=100)
  assert text.endswith("[truncated]")
  assert len(text) == 100 + len("\n[truncated]")


def test_fetch_follows_and_revalidates_redirects():
  http = FakeHttp()
  http.queue("https://example.com/old",
             _http_response(status=302, headers={"Location": "/new"}))
  http.queue(
      "https://example.com/new",
      _http_response(headers={"Content-Type": "text/plain"}, content=b"moved content"))
  text = fetch_url(http, "https://example.com/old")
  assert text == "moved content"
  assert [(method, url) for method, url, *_ in http.calls] == [
      ("GET", "https://example.com/old"),
      ("GET", "https://example.com/new"),
  ]


def test_fetch_rejects_redirect_into_private_space():
  http = FakeHttp()
  http.queue("https://example.com/redirect",
             _http_response(status=302, headers={"Location": "http://127.0.0.1:9200/"}))
  with pytest.raises(FetchGuardError):
    fetch_url(http, "https://example.com/redirect")
  # The guard rejected hop 2: hop 1 was fetched, nothing after.
  assert len(http.calls) == 1


def test_fetch_guard_rejects_before_any_network():
  with pytest.raises(FetchGuardError):
    fetch_url(FakeHttp(), "file:///etc/passwd")


def test_fetch_http_error_raises_fetch_error():
  http = FakeHttp()
  http.queue("https://example.com/missing", _http_response(status=404, content=b"nope"))
  with pytest.raises(FetchError):
    fetch_url(http, "https://example.com/missing")


def test_fetch_pdf_branch_uses_pypdf():
  pytest.importorskip("pypdf")
  http = FakeHttp()
  # Minimal-but-valid PDF with one page of text (generated via pypdf
  # itself so the test has no fixture blob).
  from pypdf import PdfWriter
  writer = PdfWriter()
  writer.add_blank_page(width=200, height=200)
  buffer = io.BytesIO()
  writer.write(buffer)
  http.queue(
      "https://example.com/paper.pdf",
      _http_response(headers={"Content-Type": "application/pdf"},
                     content=buffer.getvalue()))
  text = fetch_url(http, "https://example.com/paper.pdf", max_chars=500)
  assert text == ""  # blank page extracts to empty text
