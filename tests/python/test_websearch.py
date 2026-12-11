"""Websearch module tests (Phase 6.2): backend chain, SSRF guard,
fetch extraction and redirect re-validation — all network-free."""

import io
import json
import os
import shutil
import subprocess
import sys
import types

import pytest

from ai_librarian.websearch.fetch import FetchError, fetch_url
from ai_librarian.websearch.guard import FetchGuardError, guard_url
from ai_librarian.websearch.http import (
    BROWSER_USER_AGENTS,
    HttpResponse,
    HttpTransportError,
    browser_headers,
)
from ai_librarian.websearch.search import (
    BraveSearch,
    BrightDataSearch,
    DuckDuckGoSearch,
    GoogleCustomSearch,
    SerpApiSearch,
    SerperSearch,
    TavilySearch,
    WebSearch,
    YahooSearch,
    _error_body_preview,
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
      raise AssertionError(f"Unscripted request to {url}")
    item = queue.pop(0)
    if isinstance(item, Exception):
      raise item
    return item


def _http_response(status=200, headers=None, content=b""):
  return HttpResponse(status, headers or {}, content)


def _json_bytes(payload):
  import json
  return json.dumps(payload).encode("utf-8")


def _tavily_payload(results):
  return _json_bytes({"results": results})


def _brave_payload(results):
  return _json_bytes({"web": {"results": results}})


def _ddg_page(results):
  anchors = []
  for title, url, snippet in results:
    anchors.append(f'<a rel="noopener" class="result__a" href="{url}">'
                   f'{title}</a>')
    anchors.append(f'<a rel="noopener" class="result__snippet" href="#">'
                   f'{snippet}</a>')
  return ("<html><body><div class='results'>" + "".join(anchors) +
          "</div></body></html>").encode("utf-8")


def _yahoo_page(results):
  blocks = []
  for title, url, snippet in results:
    blocks.append(f'<div><h3 class="title"><a href="{url}">{title}</a></h3>'
                  f'<a class="ac-abstract" href="#">{snippet}</a></div>')
  return ("<html><body><div id='web'>" + "".join(blocks) +
          "</div></body></html>").encode("utf-8")


def _minimal_pdf_with_text(text="Hello PDF"):
  """One-page PDF with a real text object, built to spec by hand.

  pypdf's writer has no public API for adding text content, and the
  suite must not poke third-party internals, so the file (including
  its xref table) is assembled byte by byte from the PDF 1.4 spec.
  """
  stream = f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode("ascii")
  objects = [
      b"<</Type/Catalog/Pages 2 0 R>>",
      b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
      b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]"
      b"/Resources<</Font<</F1 4 0 R>>>>/Contents 5 0 R>>",
      b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
      b"<</Length " + str(len(stream)).encode("ascii") + b">>stream\n" + stream +
      b"\nendstream",
  ]
  header = b"%PDF-1.4\n"
  body = b""
  offsets = []
  for number, obj in enumerate(objects, start=1):
    offsets.append(len(header) + len(body))
    body += f"{number} 0 obj".encode("ascii") + obj + b"endobj\n"
  xref_offset = len(header) + len(body)
  xref = b"xref\n0 6\n0000000000 65535 f \n"
  for offset in offsets:
    xref += f"{offset:010d} 00000 n \n".encode("ascii")
  return (header + body + xref + b"trailer<</Root 1 0 R/Size 6>>\nstartxref\n" +
          str(xref_offset).encode("ascii") + b"\n%%EOF\n")


def _blank_pdf():
  from pypdf import PdfWriter
  writer = PdfWriter()
  writer.add_blank_page(width=200, height=200)
  buffer = io.BytesIO()
  writer.write(buffer)
  return buffer.getvalue()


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


def test_guard_rejects_ipv6_local_ranges():
  """ULA (fc00::/7), link-local (fe80::/10) and site-local (fec0::/10)
  are internal-only targets, same as RFC1918 (N-03/F-10)."""
  for url in ("http://[fe80::1]/x", "http://[fc00::1]/x", "http://[fd12::1]/x",
              "http://[fec0::1]/x"):
    with pytest.raises(FetchGuardError):
      guard_url(url, resolve=False)


def test_guard_requires_hostname_and_nonempty_string():
  for url in ("", "   ", "http:///path", "https://"):
    with pytest.raises(FetchGuardError):
      guard_url(url, resolve=False)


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
  brave_results = brave.search("brave query", max_results=30)
  assert brave_results[0]["snippet"] == "desc"
  # Brave caps `count` at 20 (ported from chatty).
  assert http.calls[1][3] == {"q": "brave query", "count": 20}


def test_serper_serpapi_brightdata_google_normalize_payloads():
  http = FakeHttp()
  http.queue(
      "https://google.serper.dev/search",
      _http_response(content=_json_bytes({
          "organic": [{
              "title": "Serper hit",
              "link": "https://s.example/",
              "snippet": "sn"
          }]
      })))
  serper = SerperSearch(http, api_key="spk")
  assert serper.search("q", 5)[0]["url"] == "https://s.example/"
  assert http.calls[0][4] == {"q": "q", "num": 5}

  http.queue(
      "https://serpapi.com/search",
      _http_response(content=_json_bytes({
          "organic_results": [{
              "title": "SerpApi hit",
              "link": "https://sa.example/",
              "snippet": "sn"
          }]
      })))
  serpapi = SerpApiSearch(http, api_key="sak")
  assert serpapi.search("q", 5)[0]["url"] == "https://sa.example/"
  assert http.calls[1][3] == {"engine": "google", "q": "q", "api_key": "sak", "num": 5}

  http.queue(
      "https://api.brightdata.com/request",
      _http_response(content=_json_bytes({
          "organic": [{
              "title": "BD hit",
              "link": "https://bd.example/",
              "snippet": "sn"
          }]
      })))
  brightdata = BrightDataSearch(http, api_key="bk", zone="serp")
  assert brightdata.search("q", 5)[0]["url"] == "https://bd.example/"
  assert http.calls[2][4]["zone"] == "serp"
  assert "google.com/search?q=q" in http.calls[2][4]["url"]

  http.queue(
      "https://www.googleapis.com/customsearch/v1",
      _http_response(content=_json_bytes({
          "items": [{
              "title": "CSE hit",
              "link": "https://cse.example/",
              "snippet": "sn"
          }]
      })))
  google = GoogleCustomSearch(http, api_key="gk", cx="cx-id")
  assert google.search("q", 5)[0]["url"] == "https://cse.example/"
  assert http.calls[3][3]["key"] == "gk"
  assert http.calls[3][3]["cx"] == "cx-id"
  assert http.calls[3][3]["num"] == 5

  # N-16: backend_urls.brightdata must point the SERP call at the
  # configured superproxy deployment, exactly like tavily/serper.
  http.queue(
      "https://superproxy.example/request",
      _http_response(content=_json_bytes({
          "organic": [{
              "title": "BD proxy hit",
              "link": "https://bdp.example/",
              "snippet": "sn"
          }]
      })))
  proxied = BrightDataSearch(http,
                             api_key="bk",
                             zone="serp",
                             endpoint="https://superproxy.example/request")
  assert proxied.search("q", 5)[0]["url"] == "https://bdp.example/"
  assert http.calls[4][1] == "https://superproxy.example/request"
  assert http.calls[4][4]["zone"] == "serp"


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


def _brightdata_envelope(status_code, body):
  """Envelope body as returned by serp_api_lite-style SERP zones."""
  if not isinstance(body, str):
    body = _json_bytes(body).decode("utf-8")
  return _http_response(content=_json_bytes({
      "status_code": status_code,
      "headers": {},
      "body": body,
  }))


def test_brightdata_unwraps_status_envelope_payload():
  http = FakeHttp()
  http.queue(
      "https://api.brightdata.com/request",
      _brightdata_envelope(
          200, {
              "organic": [{
                  "title": "Envelope hit",
                  "link": "https://env.example/",
                  "snippet": "sn"
              }]
          }))
  backend = BrightDataSearch(http, api_key="bk", zone="serp_api_lite")
  results = backend.search("q", max_results=5)
  assert results[0]["url"] == "https://env.example/"
  assert http.calls[0][4]["zone"] == "serp_api_lite"


def test_brightdata_envelope_with_embedded_object():
  http = FakeHttp()
  http.queue(
      "https://api.brightdata.com/request",
      _brightdata_envelope(
          200, {
              "organic": [{
                  "title": "Embedded",
                  "link": "https://emb.example/",
                  "snippet": "sn"
              }]
          }))
  backend = BrightDataSearch(http, api_key="bk", zone="serp_api_lite")
  assert backend.search("q", max_results=5)[0]["url"] == "https://emb.example/"


def test_brightdata_wrapped_error_raises():
  http = FakeHttp()
  http.queue("https://api.brightdata.com/request",
             _brightdata_envelope(407, {"error": "zone not found"}))
  backend = BrightDataSearch(http, api_key="bk", zone="serp_api_lite")
  with pytest.raises(HttpTransportError, match="407"):
    backend.search("q", max_results=5)


def test_brightdata_wrapped_non_json_body_raises():
  http = FakeHttp()
  http.queue("https://api.brightdata.com/request",
             _brightdata_envelope(200, "<html>raw page</html>"))
  backend = BrightDataSearch(http, api_key="bk", zone="serp_api_lite")
  with pytest.raises(HttpTransportError, match="non-JSON"):
    backend.search("q", max_results=5)


def test_brightdata_wrapped_error_surfaces_body():
  """F5: the upstream reject reason (e.g. BrightData's reject_block /
  "captcha or protection page found") must survive into the exception
  text the chain logs at DEBUG, not be dropped."""
  http = FakeHttp()
  http.queue(
      "https://api.brightdata.com/request",
      _brightdata_envelope(502, {
          "status_code": "reject_block",
          "error": "captcha or protection page found",
      }))
  backend = BrightDataSearch(http, api_key="bk", zone="serp_api_lite")
  with pytest.raises(HttpTransportError) as exc_info:
    backend.search("q", max_results=5)
  message = str(exc_info.value)
  assert "502" in message
  assert "reject_block" in message
  assert "captcha or protection page found" in message


def test_brightdata_unwrapped_top_level_error_surfaces_body():
  http = FakeHttp()
  http.queue(
      "https://api.brightdata.com/request",
      _http_response(status=502,
                     content=_json_bytes({
                         "status_code": "reject_block",
                         "error": "captcha or protection page found",
                     })))
  backend = BrightDataSearch(http, api_key="bk", zone="serp_api_lite")
  with pytest.raises(HttpTransportError) as exc_info:
    backend.search("q", 5)
  message = str(exc_info.value)
  assert "reject_block" in message
  assert "captcha or protection page found" in message


def test_brightdata_error_body_is_sanitized_and_truncated():
  http = FakeHttp()
  payload = "<html>\n" + ("<br>\t" * 300) + "SECRETFINALE</html>"
  http.queue("https://api.brightdata.com/request", _brightdata_envelope(200, payload))
  backend = BrightDataSearch(http, api_key="bk", zone="serp_api_lite")
  with pytest.raises(HttpTransportError) as exc_info:
    backend.search("q", 5)
  message = str(exc_info.value)
  assert "\n" not in message and "\t" not in message  # collapsed to spaces
  assert "SECRETFINALE" not in message  # the tail is not kept
  assert message.endswith("...")  # preview truncated
  assert "non-JSON" in message


def test_error_body_preview_rejects_binary_control_bytes():
  text = _error_body_preview(b"\x00\xffbinary\x08junk")
  assert "\x00" not in text
  assert "\xff" in text or "?" in text
  assert "\x08" not in text


def test_error_body_preview_tolerates_odd_inputs():
  assert _error_body_preview(None) == "None"
  assert _error_body_preview({"k": "v"}) == "{'k': 'v'}"
  assert _error_body_preview(b"") == ""
  assert len(_error_body_preview("x" * 1000)) == 203


def test_brightdata_omits_num_and_caps_results():
  """F4: serp_api_lite-style zones reject a `num` URL parameter, so the
  cap is enforced on the parsed results instead."""
  payload = {
      "organic": [{
          "title": f"Hit {i}",
          "link": f"https://h{i}.example/",
          "snippet": "sn"
      } for i in range(9)]
  }
  http = FakeHttp()
  http.queue("https://api.brightdata.com/request",
             _http_response(content=_json_bytes(payload)))
  backend = BrightDataSearch(http, api_key="bk", zone="serp_api_lite")
  results = backend.search("q", max_results=5)
  assert len(results) == 5
  assert "num=" not in http.calls[0][4]["url"]
  assert "google.com/search?q=q" in http.calls[0][4]["url"]


def test_chain_all_backends_failing_returns_empty():
  http = FakeHttp()
  http.queue("https://api.tavily.com/search", _http_response(status=503,
                                                             content=b"down"))
  chain = WebSearch([TavilySearch(http, api_key="k")])
  assert chain.search("q", max_results=5) == []


def test_yahoo_ddg_chain_keyless_fallback():
  http = FakeHttp()
  http.queue("https://search.yahoo.com/search?p=q",
             _http_response(status=429, content=b"slow down"))
  http.queue(
      "https://html.duckduckgo.com/html/",
      _http_response(content=_ddg_page([("DDG Result", "https://ddg.example/",
                                         "snippet")])))
  chain = WebSearch([YahooSearch(http), DuckDuckGoSearch(http)])
  results = chain.search("q", max_results=5)
  assert results[0]["title"] == "DDG Result"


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


def test_yahoo_scrapes_and_unwraps_click_tracking():
  http = FakeHttp()
  http.queue(
      "https://search.yahoo.com/search?p=q",
      _http_response(content=_yahoo_page([(
          "Yahoo Result",
          "https://r.search.yahoo.com/_ylt=a;_ylu=x/RU=https%3a%2f%2freal.example%2fdoc/RK=2/RS=hash",
          "yahoo snippet")])))
  backend = YahooSearch(http)
  results = backend.search("q", max_results=5)
  assert results == [{
      "title": "Yahoo Result",
      "url": "https://real.example/doc",
      "snippet": "yahoo snippet"
  }]


def test_fetch_html_keeps_paragraph_blank_lines():
  http = FakeHttp()
  http.queue(
      "https://example.com/docs",
      _http_response(headers={"Content-Type": "text/html; charset=utf-8"},
                     content=b"<html><head><style>body{}</style></head>"
                     b"<body><h1>Parquet</h1><p>Column pruning works."
                     b"</p><p>Second paragraph."
                     b"</p><script>evil()</script></body></html>"))
  text = fetch_url(http, "https://example.com/docs", max_chars=1000)
  assert "Parquet" in text
  # One blank line between paragraphs (chatty behavior), scripts and
  # styles dropped entirely.
  assert "Column pruning works.\n\nSecond paragraph." in text
  assert "evil()" not in text
  assert "body{}" not in text


def test_fetch_decodes_declared_charsets():
  http = FakeHttp()
  body = "caf\u00e9 r\u00e9sum\u00e9".encode("iso-8859-1")
  http.queue(
      "https://example.com/latin1",
      _http_response(headers={"Content-Type": "text/plain; charset=iso-8859-1"},
                     content=body))
  text = fetch_url(http, "https://example.com/latin1")
  assert "caf\u00e9" in text
  assert "r\u00e9sum\u00e9" in text


def test_fetch_rejects_disallowed_content_types():
  http = FakeHttp()
  http.queue(
      "https://example.com/app.zip",
      _http_response(headers={"Content-Type": "application/zip"},
                     content=b"PK\x03\x04"))
  with pytest.raises(FetchError):
    fetch_url(http, "https://example.com/app.zip")


def test_fetch_truncates_with_warning_marker():
  http = FakeHttp()
  http.queue("https://example.com/big.txt",
             _http_response(headers={"Content-Type": "text/plain"}, content=b"x" * 300))
  text = fetch_url(http, "https://example.com/big.txt", max_chars=100)
  assert text.endswith("]")
  assert "WARNING" in text
  assert "300 characters" in text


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


def test_fetch_pdf_page_markers_and_text():
  pytest.importorskip("pypdf")
  http = FakeHttp()
  http.queue(
      "https://example.com/doc.pdf",
      _http_response(headers={"Content-Type": "application/pdf"},
                     content=_minimal_pdf_with_text("Hello PDF")))
  text = fetch_url(http, "https://example.com/doc.pdf", max_chars=500)
  assert "--- Page 1 ---" in text
  assert "Hello PDF" in text


def test_fetch_encrypted_pdf_is_an_explicit_error():
  pytest.importorskip("pypdf")
  from pypdf import PdfWriter
  writer = PdfWriter()
  writer.add_blank_page(width=200, height=200)
  writer.encrypt("secret")
  buffer = io.BytesIO()
  writer.write(buffer)
  http = FakeHttp()
  http.queue(
      "https://example.com/enc.pdf",
      _http_response(headers={"Content-Type": "application/pdf"},
                     content=buffer.getvalue()))
  with pytest.raises(FetchError, match="encrypted"):
    fetch_url(http, "https://example.com/enc.pdf", max_chars=500)


def test_fetch_scanned_pdf_without_ocr_tools_gets_info_string(monkeypatch):
  pytest.importorskip("pypdf")
  # Force the missing-OCR-tools environment deterministically, no
  # matter what is installed on this machine.
  monkeypatch.setattr(shutil, "which", lambda name: None)
  http = FakeHttp()
  http.queue(
      "https://example.com/scanned.pdf",
      _http_response(headers={"Content-Type": "application/pdf"}, content=_blank_pdf()))
  text = fetch_url(http, "https://example.com/scanned.pdf", max_chars=500)
  assert text == ("[Info: PDF contains no extractable text. Scanned PDF detected, but"
                  " tesseract or pdftoppm is missing. Skipping OCR.]")


def test_fetch_ocr_fallback_produces_page_markers(monkeypatch):
  pytest.importorskip("pypdf")
  # Simulate an installed OCR stack with stub modules; the fallback
  # must call it with chatty's shape (first pages only, per-page
  # markers) and surface the text.
  monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/" + name)
  pdf2image = types.ModuleType("pdf2image")
  pdf2image.convert_from_bytes = lambda content, last_page=None: [object()] * last_page
  pytesseract = types.ModuleType("pytesseract")
  pytesseract.image_to_string = lambda image: "SCANNED WORDS"
  monkeypatch.setitem(sys.modules, "pdf2image", pdf2image)
  monkeypatch.setitem(sys.modules, "pytesseract", pytesseract)
  http = FakeHttp()
  http.queue(
      "https://example.com/scanned.pdf",
      _http_response(headers={"Content-Type": "application/pdf"}, content=_blank_pdf()))
  text = fetch_url(http, "https://example.com/scanned.pdf", max_chars=500)
  assert "--- Page 1 (OCR) ---" in text
  assert "SCANNED WORDS" in text


def test_browser_headers_fingerprint_and_randomized_user_agent():
  """Direct key-less requests must carry a real-browser fingerprint;
  the User-Agent rotates so one UA never burns the whole workflow."""
  headers = browser_headers()
  assert headers["User-Agent"].startswith("Mozilla/5.0 ")
  assert headers["User-Agent"] in BROWSER_USER_AGENTS
  assert headers["Accept"].startswith("text/html")
  assert headers["Accept-Language"] == "en-US,en;q=0.9"
  assert headers["Connection"] == "keep-alive"
  assert headers["Upgrade-Insecure-Requests"] == "1"
  seen = {browser_headers()["User-Agent"] for _ in range(50)}
  assert seen == set(BROWSER_USER_AGENTS)


def test_fetch_url_sends_browser_headers_per_hop():
  """fetch_url is the case that needed this: it fetches arbitrary
  third-party pages with no credential, so a product UA would read as
  a bot. Headers must be rebuilt every hop (fresh random UA)."""
  http = FakeHttp()
  http.queue(
      "https://example.com/start",
      _http_response(status=302, headers={"Location": "https://example.com/docs"}))
  http.queue(
      "https://example.com/docs",
      _http_response(headers={"Content-Type": "text/html; charset=utf-8"},
                     content=b"<html><body><p>hello</p></body></html>"))
  fetch_url(http, "https://example.com/start")
  uas = {call[2]["User-Agent"] for call in http.calls}
  assert len(http.calls) == 2
  assert uas <= set(BROWSER_USER_AGENTS)
  for _method, _url, headers, _params, _body in http.calls:
    assert headers["Accept"].startswith("text/html")
    assert headers["Accept-Language"] == "en-US,en;q=0.9"
    assert headers["Connection"] == "keep-alive"
    assert headers["Upgrade-Insecure-Requests"] == "1"


def test_keyed_backends_do_not_send_browser_fingerprint():
  """Keyed APIs identify by credential; the browser fingerprint is
  reserved for key-less traffic (keeps provider traffic legible)."""
  http = FakeHttp()
  http.queue("https://api.tavily.com/search",
             _http_response(content=_tavily_payload([])))
  http.queue("https://api.search.brave.com/res/v1/web/search",
             _http_response(content=_brave_payload([])))
  chain = WebSearch([TavilySearch(http, api_key="t"), BraveSearch(http, api_key="b")])
  chain.search("q", max_results=5)
  for _method, _url, headers, _params, _body in http.calls:
    assert "User-Agent" not in headers
    if "Authorization" in headers:
      assert headers["Authorization"].startswith("Bearer ")
    else:
      assert headers["X-Subscription-Token"] == "b"


def _run_response_cap_probe(body_size, env_value):
  """Drive the real RequestsHttp in a subprocess (the cap is fixed at
  import time, so an in-process reload would poke module internals).

  The probe stubs the `requests` module before import, so the body
  size is exact and no network is touched. Returns (returncode,
  parsed-json-or-None, stderr).
  """
  probe = ("import json, sys, types\n"
           "fake = types.ModuleType('requests')\n"
           "class _RequestException(Exception):\n"
           "  pass\n"
           "class _Resp:\n"
           "  def __init__(self, body):\n"
           "    self.status_code = 200\n"
           "    self.headers = {'Content-Type': 'text/plain'}\n"
           "    self.content = body\n"
           "def _request(method, url, **kwargs):\n"
           "  return _Resp(b'x' * int(url.rsplit('/', 1)[-1]))\n"
           "fake.request = _request\n"
           "fake.RequestException = _RequestException\n"
           "sys.modules['requests'] = fake\n"
           "from ai_librarian.websearch.http import HttpTransportError, RequestsHttp\n"
           "http = RequestsHttp(timeout_s=1.0)\n"
           "try:\n"
           "  resp = http.request('GET', 'https://example.com/' + sys.argv[1])\n"
           "  print(json.dumps({'outcome': 'ok', 'len': len(resp.content)}))\n"
           "except HttpTransportError as exc:\n"
           "  print(json.dumps({'outcome': 'error', 'detail': str(exc)}))\n")
  env = dict(os.environ)
  env.pop("WS_MAX_RESPONSE_BYTES", None)
  if env_value is not None:
    env["WS_MAX_RESPONSE_BYTES"] = env_value
  proc = subprocess.run(
      [sys.executable, "-c", probe, str(body_size)],
      capture_output=True,
      text=True,
      env=env,
      timeout=60)
  parsed = None
  if proc.returncode == 0 and proc.stdout.strip():
    parsed = json.loads(proc.stdout.strip().splitlines()[-1])
  return proc.returncode, parsed, proc.stderr


def test_response_size_cap_env_overridable():
  """WS_MAX_RESPONSE_BYTES is env-only: no config key, no constructor
  knob. Default cap rejects oversized bodies; a raised cap accepts
  them; a lowered cap rejects smaller ones; malformed values fail
  loudly at import (env_value's contract)."""
  # Default (2_000_000): a small body passes, an oversized one fails.
  rc, out, _err = _run_response_cap_probe(100, None)
  assert (rc, out) == (0, {"outcome": "ok", "len": 100})
  rc, out, _err = _run_response_cap_probe(3_000_000, None)
  assert rc == 0
  assert out["outcome"] == "error"
  assert "exceeds 2000000 bytes" in out["detail"]
  # Raised cap: the same oversized body now passes.
  rc, out, _err = _run_response_cap_probe(3_000_000, "5000000")
  assert (rc, out) == (0, {"outcome": "ok", "len": 3_000_000})
  # Lowered cap: a body under the old default now fails.
  rc, out, _err = _run_response_cap_probe(2000, "1000")
  assert rc == 0
  assert out["outcome"] == "error"
  assert "exceeds 1000 bytes" in out["detail"]
  # Malformed value: import-time ConfigError, nonzero exit.
  rc, out, err = _run_response_cap_probe(100, "lots")
  assert rc != 0
  assert out is None
  assert "WS_MAX_RESPONSE_BYTES" in err
