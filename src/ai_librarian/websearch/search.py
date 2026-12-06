"""Web search backends and the first-with-results chain.

Each backend speaks one search API through the injected HTTP transport
and returns structured results — `{"title", "url", "snippet"}` dicts —
never display strings. `WebSearch` walks the configured backend list
and returns the first backend's results; a failing or empty backend
is skipped (logged), so the chain degrades to "no web results" instead
of crashing. Rendering for the LLM happens at the loop boundary via
`format_for_llm`.

Why "first-with-results": websearch is a fallback lane — it's only
consulted when the import gate found EXTERNAL or UNRESOLVABLE roots
that can't be satisfied from local indexes or the ecosystem registry.
The first backend that returns results wins; the rest are skipped,
so latency is bounded by the fastest responsive backend, not the sum.

Backend contract:

  * Each backend constructor takes an `http` transport (shared per
    run — connection reuse matters when the backend chain has rate
    limits).
  * `search(query, max_results)` -> List[{"title", "url", "snippet"}]
  * Failures return empty list (logged), never raise.

The chain is built once per CLI run in `cli._websearch_tools()` and
shared across every package the command touches. Rebuilding per
package would re-prime backend rate limits and drop connection pools.

SSRF guard note: backends never talk directly to the network — they go
through the injected `http` transport, which in production is wrapped
by `fetch_url`'s SSRF guard (redirects validated one hop at a time).

Backends mirror chatty's `tool_search_web` inventory: Tavily, Brave,
Google Programmable Search, Serper, SerpApi, Bright Data, and the two
keyless HTML scrapers (DuckDuckGo, Yahoo) as last resorts, plus our
own SearXNG self-hosted path.
"""

import json
import logging
import re
from html import unescape
from urllib.parse import parse_qs, quote_plus, unquote, urlsplit

from bs4 import BeautifulSoup, UnicodeDammit

from ai_librarian.websearch.guard import FetchGuardError
from ai_librarian.websearch.http import HttpTransportError, browser_headers

__all__ = [
    "SearchBackend",
    "TavilySearch",
    "BraveSearch",
    "GoogleCustomSearch",
    "SerperSearch",
    "SerpApiSearch",
    "BrightDataSearch",
    "SearxngSearch",
    "DuckDuckGoSearch",
    "YahooSearch",
    "WebSearch",
    "format_for_llm",
]

_LOG = logging.getLogger(__name__)

# Cap on provider-body context embedded into error messages: enough to
# carry BrightData's error reason (e.g. "captcha or protection page
# found") without flooding the debug log with a whole SERP page.
_ERROR_BODY_MAX_CHARS = 200


def _error_body_preview(content):
  """Bytes/str → short, single-line, printable preview for error text."""
  if isinstance(content, (bytes, bytearray)):
    text = content.decode("utf-8", errors="replace")
  else:
    text = content if isinstance(content, str) else repr(content)
  text = " ".join(text.split())
  # Printable text stays (Unicode included); control bytes and DEL
  # become "?" so no raw newline can break the log line.
  text = "".join(ch if ord(ch) >= 32 and ord(ch) != 127 else "?" for ch in text)
  if len(text) > _ERROR_BODY_MAX_CHARS:
    text = text[:_ERROR_BODY_MAX_CHARS] + "..."
  return text


def _decode_markup(content):
  """Bytes → text via UnicodeDammit (declared-charset and BOM sniffing)."""
  dammit = UnicodeDammit(content, ["utf-8", "windows-1252"], is_html=True)
  return dammit.unicode_markup or ""


def _results_from_payload(payload, snippet_key, url_key="url"):
  """Normalize a JSON result list into structured dicts.

  Unknown payload shapes yield no results (loudly skipped by the
  chain), so upstream API drift degrades instead of raising. The
  payload key holding the target URL varies by API (`url` for most,
  `link` for the Google-flavored SERP APIs).
  """
  if not isinstance(payload, list):
    return []
  results = []
  for item in payload:
    if not isinstance(item, dict):
      continue
    title = item.get("title") or ""
    url = item.get(url_key) or ""
    snippet = item.get(snippet_key) or ""
    if not url:
      continue
    results.append({"title": str(title), "url": str(url), "snippet": str(snippet)})
  return results


class SearchBackend:
  """Abstract search backend over one API."""

  name = "abstract"

  def __init__(self, http):
    self._http = http

  def search(self, query, max_results):
    raise NotImplementedError


class TavilySearch(SearchBackend):
  """Tavily REST API, keyed by `TAVILY_API_KEY`."""

  name = "tavily"
  _ENDPOINT = "https://api.tavily.com/search"

  def __init__(self, http, api_key, endpoint=None):
    super().__init__(http)
    self._api_key = api_key
    self._endpoint = endpoint or self._ENDPOINT

  def search(self, query, max_results):
    response = self._http.request("POST",
                                  self._endpoint,
                                  headers={
                                      "Authorization": f"Bearer {self._api_key}",
                                      "Content-Type": "application/json",
                                  },
                                  json_body={
                                      "query": query,
                                      "max_results": max_results,
                                  })
    if response.status != 200:
      raise HttpTransportError(f"The tavily backend returned HTTP {response.status} "
                               f"({_error_body_preview(response.content)})")
    payload = json.loads(response.content.decode("utf-8", errors="replace"))
    return _results_from_payload(payload.get("results"), "content")


class BraveSearch(SearchBackend):
  """Brave Search API, keyed by `BRAVE_API_KEY`."""

  name = "brave"
  _ENDPOINT = "https://api.search.brave.com/res/v1/web/search"

  def __init__(self, http, api_key, endpoint=None):
    super().__init__(http)
    self._api_key = api_key
    self._endpoint = endpoint or self._ENDPOINT

  def search(self, query, max_results):
    response = self._http.request("GET",
                                  self._endpoint,
                                  headers={
                                      "X-Subscription-Token": self._api_key,
                                      "Accept": "application/json",
                                  },
                                  params={
                                      "q": query,
                                      "count": min(max_results, 20),
                                  })
    if response.status != 200:
      raise HttpTransportError(f"The brave backend returned HTTP {response.status} "
                               f"({_error_body_preview(response.content)})")
    payload = json.loads(response.content.decode("utf-8", errors="replace"))
    return _results_from_payload((payload.get("web") or {}).get("results"),
                                 "description")


class GoogleCustomSearch(SearchBackend):
  """Google Programmable Search JSON API (`GOOGLE_API_KEY` + `GOOGLE_CSE_ID`).

  Both credentials are required; the API caps `num` at 10.
  """

  name = "google"
  _ENDPOINT = "https://www.googleapis.com/customsearch/v1"

  def __init__(self, http, api_key, cx, endpoint=None):
    super().__init__(http)
    self._api_key = api_key
    self._cx = cx
    self._endpoint = endpoint or self._ENDPOINT

  def search(self, query, max_results):
    response = self._http.request("GET",
                                  self._endpoint,
                                  params={
                                      "key": self._api_key,
                                      "cx": self._cx,
                                      "q": query,
                                      "num": min(max_results, 10),
                                  })
    if response.status != 200:
      raise HttpTransportError(f"The google backend returned HTTP {response.status} "
                               f"({_error_body_preview(response.content)})")
    payload = json.loads(response.content.decode("utf-8", errors="replace"))
    return _results_from_payload(payload.get("items", []), "snippet", url_key="link")


class SerperSearch(SearchBackend):
  """Serper.dev Google-flavored SERP API (`SERPER_API_KEY`)."""

  name = "serper"
  _ENDPOINT = "https://google.serper.dev/search"

  def __init__(self, http, api_key, endpoint=None):
    super().__init__(http)
    self._api_key = api_key
    self._endpoint = endpoint or self._ENDPOINT

  def search(self, query, max_results):
    response = self._http.request("POST",
                                  self._endpoint,
                                  headers={
                                      "X-API-KEY": self._api_key,
                                      "Content-Type": "application/json",
                                  },
                                  json_body={
                                      "q": query,
                                      "num": min(max_results, 20),
                                  })
    if response.status != 200:
      raise HttpTransportError(f"The serper backend returned HTTP {response.status} "
                               f"({_error_body_preview(response.content)})")
    payload = json.loads(response.content.decode("utf-8", errors="replace"))
    return _results_from_payload(payload.get("organic", []), "snippet", url_key="link")


class SerpApiSearch(SearchBackend):
  """SerpApi Google-flavored SERP API (`SERPAPI_API_KEY`)."""

  name = "serpapi"
  _ENDPOINT = "https://serpapi.com/search"

  def __init__(self, http, api_key, endpoint=None):
    super().__init__(http)
    self._api_key = api_key
    self._endpoint = endpoint or self._ENDPOINT

  def search(self, query, max_results):
    response = self._http.request("GET",
                                  self._endpoint,
                                  params={
                                      "engine": "google",
                                      "q": query,
                                      "api_key": self._api_key,
                                      "num": min(max_results, 20),
                                  })
    if response.status != 200:
      raise HttpTransportError(f"The serpapi backend returned HTTP {response.status} "
                               f"({_error_body_preview(response.content)})")
    payload = json.loads(response.content.decode("utf-8", errors="replace"))
    return _results_from_payload(payload.get("organic_results", []),
                                 "snippet",
                                 url_key="link")


class BrightDataSearch(SearchBackend):
  """Bright Data SERP API (`BRIGHTDATA_API_KEY`, zone `BRIGHTDATA_ZONE`).

  The zone identifies the customer's SERP configuration and is part of
  every request body. Zones like serp_api_lite answer inside a status
  envelope (`status_code`/`headers`/`body`); the envelope is unwrapped
  before parsing, while plain-JSON payloads pass through unchanged.
  """

  name = "brightdata"
  _ENDPOINT = "https://api.brightdata.com/request"

  def __init__(self, http, api_key, zone, endpoint=None):
    super().__init__(http)
    self._api_key = api_key
    self._zone = zone
    self._endpoint = endpoint or self._ENDPOINT

  def search(self, query, max_results):
    response = self._http.request(
        "POST",
        self._endpoint,
        headers={
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        },
        json_body={
            "zone": self._zone,
            # No `num` parameter: serp_api_lite-style zones reject it
            # (upstream strips it with an x-brd-serp-warn), so the
            # cap is enforced client-side on the parsed results.
            "url": "https://www.google.com/search?q=" + quote_plus(query),
            "format": "json",
        })
    if response.status != 200:
      raise HttpTransportError(
          f"The brightdata backend returned HTTP {response.status} "
          f"({_error_body_preview(response.content)})")
    try:
      payload = json.loads(response.content.decode("utf-8", errors="replace"))
    except ValueError as exc:
      raise HttpTransportError("The brightdata backend returned a non-JSON body: "
                               f"{_error_body_preview(response.content)}") from exc
    if "body" in payload and "status_code" in payload:
      # SERP zones like serp_api_lite wrap the payload in a status
      # envelope: surface the real upstream status, then parse the
      # inner body (a JSON string for json formats, an embedded object
      # or markdown/html text for other zone/format combinations).
      if payload["status_code"] != 200:
        raise HttpTransportError(
            f"The brightdata backend returned HTTP {payload['status_code']}"
            f" ({_error_body_preview(payload['body'])})")
      body = payload["body"]
      if isinstance(body, str):
        try:
          payload = json.loads(body)
        except ValueError as exc:
          raise HttpTransportError("The brightdata backend returned a non-JSON body: "
                                   f"{_error_body_preview(body)}") from exc
      elif isinstance(body, dict):
        payload = body
      else:
        raise HttpTransportError(
            "The brightdata backend returned an unexpected body type: "
            f"{_error_body_preview(body)}")
    return _results_from_payload(payload.get("organic", []), "snippet",
                                 url_key="link")[:max_results]


class SearxngSearch(SearchBackend):
  """Self-hosted SearXNG instance with the JSON format enabled."""

  name = "searxng"

  def __init__(self, http, base_url):
    super().__init__(http)
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
      raise FetchGuardError(f"The searxng_url {base_url!r} is not a valid base URL")
    self._endpoint = base_url.rstrip("/")

  def search(self, query, max_results):
    response = self._http.request("GET",
                                  self._endpoint,
                                  params={
                                      "q": query,
                                      "format": "json",
                                  })
    if response.status != 200:
      raise HttpTransportError(f"The searxng backend returned HTTP {response.status} "
                               f"({_error_body_preview(response.content)})")
    payload = json.loads(response.content.decode("utf-8", errors="replace"))
    return _results_from_payload(payload.get("results"), "content")


def _unwrap_redirect(href):
  """Unwrap scheme-relative and engine-redirect result links.

  Handles DuckDuckGo's `/l/?uddg=` links and Yahoo's
  `r.search.yahoo.com` click-tracking wrappers, returning the real
  target URL or "" when the link is not a result link.
  """
  if href.startswith("//"):
    href = "https:" + href
  parts = urlsplit(href)
  host = parts.netloc or ""
  if "duckduckgo.com" in host and parts.path.startswith("/l/"):
    target = parse_qs(parts.query).get("uddg", [""])[0]
    return unescape(target) if target else ""
  if "r.search.yahoo.com" in host:
    # Yahoo click-tracking URLs embed the target percent-encoded in
    # the `RU=` path segment: /RU=https%3a%2f%2fexample.com%2f/...
    match = re.search(r"/RU=([^/]+)/", parts.path)
    if match:
      return unquote(match.group(1))
    return ""
  return href


def _strip_inline_tags(text):
  """Remove residual highlight markup (e.g. `<b>` snippets)."""
  return re.sub(r"<[^>]+>", "", text or "")


def _ddg_results(soup):
  """Pairs `result__a` titles with their `result__snippet` siblings.

  Walks anchors in document order; a snippet attaches to the most
  recent title that has none, mirroring how the endpoint lays out a
  result block.
  """
  results = []
  for anchor in soup.find_all("a"):
    classes = anchor.get("class") or []
    if "result__a" in classes:
      results.append({
          "url": anchor.get("href") or "",
          "title": anchor.get_text(" ", strip=True),
          "snippet": "",
      })
    elif "result__snippet" in classes and results:
      last = results[-1]
      if not last["snippet"]:
        last["snippet"] = anchor.get_text(" ", strip=True)
  return results


def _yahoo_results(soup):
  """Extracts Yahoo SERP entries: `<h3 class=title>` + `ac-abstract`.

  Yahoo wraps every title anchor in a click-tracking redirect; the
  wrapper is unwrapped later by `_unwrap_redirect`. Abstracts attach
  to the most recent title, mirroring the DDG pairing rule.
  """
  results = []
  for heading in soup.find_all("h3", class_="title"):
    anchor = heading.find("a")
    if anchor is None:
      continue
    results.append({
        "url": anchor.get("href") or "",
        "title": anchor.get_text(" ", strip=True),
        "snippet": "",
    })
  abstracts = [
      tag.get_text(" ", strip=True) for tag in soup.find_all("a", class_="ac-abstract")
  ]
  available = iter(abstracts)
  for result in results:
    snippet = next(available, "")
    if snippet:
      result["snippet"] = snippet
  return results


class DuckDuckGoSearch(SearchBackend):
  """Keyless last resort: scrapes the DDG HTML endpoint.

  The most fragile backend by far; failure mode is safe — it raises
  or returns nothing and the chain moves on. Kept because it makes
  the keyless path work out of the box.
  """

  name = "duckduckgo"
  _ENDPOINT = "https://html.duckduckgo.com/html/"

  def search(self, query, max_results):
    response = self._http.request("GET",
                                  self._ENDPOINT,
                                  headers=browser_headers(),
                                  params={"q": query})
    if response.status != 200:
      raise HttpTransportError(
          f"The duckduckgo backend returned HTTP {response.status} "
          f"({_error_body_preview(response.content)})")
    soup = BeautifulSoup(_decode_markup(response.content), "lxml")
    results = []
    for item in _ddg_results(soup):
      url = _unwrap_redirect(item["url"])
      title = _strip_inline_tags(item["title"])
      if not url or not title:
        continue
      results.append({
          "title": title,
          "url": url,
          "snippet": _strip_inline_tags(item["snippet"]),
      })
      if len(results) >= max_results:
        break
    return results


class YahooSearch(SearchBackend):
  """Keyless last resort: scrapes Yahoo's HTML SERP.

  Same fragility caveat as the DDG scraper. Titles are anchored
  under `<h3 class="title">`, snippets under `ac-abstract` anchors,
  and result URLs come wrapped in Yahoo click-tracking redirects.
  """

  name = "yahoo"
  _URL = "https://search.yahoo.com/search?p="

  def search(self, query, max_results):
    url = self._URL + quote_plus(query)
    response = self._http.request("GET", url, headers=browser_headers())
    if response.status != 200:
      raise HttpTransportError(f"The yahoo backend returned HTTP {response.status} "
                               f"({_error_body_preview(response.content)})")
    soup = BeautifulSoup(_decode_markup(response.content), "lxml")
    results = []
    for item in _yahoo_results(soup):
      target = _unwrap_redirect(item["url"])
      title = _strip_inline_tags(item["title"])
      if not target or not title:
        continue
      results.append({
          "title": title,
          "url": target,
          "snippet": _strip_inline_tags(item["snippet"]),
      })
      if len(results) >= max_results:
        break
    return results


class WebSearch:
  """First-with-results chain over the configured backend list."""

  def __init__(self, backends):
    if not backends:
      raise ValueError("WebSearch needs at least one backend")
    self._backends = list(backends)

  def search(self, query, max_results=5):
    """First backend's non-empty results, or `[]` when all fail/come
    up empty (degradation is the caller's decision)."""
    for backend in self._backends:
      try:
        results = backend.search(query, max_results)
      except (HttpTransportError, FetchGuardError, ValueError) as exc:
        _LOG.debug("websearch backend %s failed: %s", backend.name, exc)
        continue
      if results:
        return results
      _LOG.debug("websearch backend %s returned no results", backend.name)
    return []


def format_for_llm(results):
  """Deterministic text rendering of structured results for prompts."""
  if not results:
    return "No web results found."
  lines = []
  for index, item in enumerate(results, 1):
    lines.append(f"[{index}] {item.get('title') or '(untitled)'}")
    lines.append(f"    URL: {item.get('url', '')}")
    lines.append(f"    Snippet: {item.get('snippet', '')}")
  return "\n".join(lines)
