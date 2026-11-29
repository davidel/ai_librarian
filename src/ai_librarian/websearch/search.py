"""Web search backends and the first-with-results chain.

Each backend speaks one search API through the injected HTTP transport
and returns structured results — `{"title", "url", "snippet"}` dicts —
never display strings. `WebSearch` walks the configured backend list
and returns the first backend's results; a failing or empty backend
is skipped (logged), so the chain degrades to "no web results" instead
of crashing. Rendering for the LLM happens at the loop boundary via
`format_for_llm`.
"""

import json
import logging
import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from ai_librarian.websearch.guard import FetchGuardError
from ai_librarian.websearch.http import HttpTransportError

__all__ = [
    "SearchBackend",
    "TavilySearch",
    "BraveSearch",
    "SearxngSearch",
    "DuckDuckGoSearch",
    "WebSearch",
    "format_for_llm",
]

_LOG = logging.getLogger("ai_librarian.websearch")


def _results_from_payload(payload, snippet_key):
  """Normalize a JSON result list into structured dicts.

  Unknown payload shapes yield no results (loudly skipped by the
  chain), so upstream API drift degrades instead of raising.
  """
  if not isinstance(payload, list):
    return []
  results = []
  for item in payload:
    if not isinstance(item, dict):
      continue
    title = item.get("title") or ""
    url = item.get("url") or ""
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

  def __init__(self, http, api_key):
    super().__init__(http)
    self._api_key = api_key

  def search(self, query, max_results):
    response = self._http.request("POST",
                                  self._ENDPOINT,
                                  headers={
                                      "Authorization": f"Bearer {self._api_key}",
                                      "Content-Type": "application/json",
                                  },
                                  json_body={
                                      "query": query,
                                      "max_results": max_results,
                                  })
    if response.status != 200:
      raise HttpTransportError(f"tavily returned HTTP {response.status}")
    payload = json.loads(response.content.decode("utf-8", errors="replace"))
    return _results_from_payload(payload.get("results"), "content")


class BraveSearch(SearchBackend):
  """Brave Search API, keyed by `BRAVE_API_KEY`."""

  name = "brave"
  _ENDPOINT = "https://api.search.brave.com/res/v1/web/search"

  def __init__(self, http, api_key):
    super().__init__(http)
    self._api_key = api_key

  def search(self, query, max_results):
    response = self._http.request("GET",
                                  self._ENDPOINT,
                                  headers={
                                      "X-Subscription-Token": self._api_key,
                                      "Accept": "application/json",
                                  },
                                  params={
                                      "q": query,
                                      "count": max_results,
                                  })
    if response.status != 200:
      raise HttpTransportError(f"brave returned HTTP {response.status}")
    payload = json.loads(response.content.decode("utf-8", errors="replace"))
    return _results_from_payload((payload.get("web") or {}).get("results"),
                                 "description")


class SearxngSearch(SearchBackend):
  """Self-hosted SearXNG instance with the JSON format enabled."""

  name = "searxng"

  def __init__(self, http, base_url):
    super().__init__(http)
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
      raise FetchGuardError(f"searxng_url {base_url!r} is not a valid base URL")
    self._endpoint = base_url.rstrip("/")

  def search(self, query, max_results):
    response = self._http.request("GET",
                                  self._endpoint,
                                  params={
                                      "q": query,
                                      "format": "json",
                                  })
    if response.status != 200:
      raise HttpTransportError(f"searxng returned HTTP {response.status}")
    payload = json.loads(response.content.decode("utf-8", errors="replace"))
    return _results_from_payload(payload.get("results"), "content")


class _DdgHtmlParser(HTMLParser):
  """Extracts DDG results in document order.

  The endpoint's shape: each result has a `result__a` anchor (the
  title link) followed later by a `result__snippet` anchor. Titles
  and snippets are paired by order: a snippet attaches to the most
  recent title that has none.
  """

  def __init__(self):
    super().__init__(convert_charrefs=True)
    self.results = []
    self._mode = None
    self._buffer = []

  def handle_starttag(self, tag, attrs):
    if tag != "a":
      return
    classes = dict(attrs).get("class") or ""
    if "result__a" in classes:
      href = dict(attrs).get("href") or ""
      self.results.append({"url": href, "title": "", "snippet": ""})
      self._mode = "title"
      self._buffer = []
    elif "result__snippet" in classes and self.results:
      self._mode = "snippet"
      self._buffer = []

  def handle_endtag(self, tag):
    if tag != "a" or self._mode is None:
      return
    text = unescape("".join(self._buffer)).strip()
    if self._mode == "title" and self.results:
      self.results[-1]["title"] = text
    elif self._mode == "snippet" and self.results:
      last = self.results[-1]
      if not last["snippet"]:
        last["snippet"] = text
    self._mode = None
    self._buffer = []

  def handle_data(self, data):
    if self._mode:
      self._buffer.append(data)


def _unwrap_ddg_href(href):
  """DDG wraps result URLs in a redirect link; unwrap the real target."""
  if href.startswith("//"):
    href = "https:" + href
  parts = urlsplit(href)
  if "duckduckgo.com" in (parts.netloc or "") and parts.path.startswith("/l/"):
    target = parse_qs(parts.query).get("uddg", [""])[0]
    return unescape(target) if target else ""
  return href


def _strip_inline_tags(text):
  """Remove residual highlight markup (e.g. `<b>` snippets)."""
  return re.sub(r"<[^>]+>", "", text or "")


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
                                  headers={
                                      "Accept": "text/html",
                                  },
                                  params={"q": query})
    if response.status != 200:
      raise HttpTransportError(f"duckduckgo returned HTTP {response.status}")
    parser = _DdgHtmlParser()
    parser.feed(response.content.decode("utf-8", errors="replace"))
    results = []
    for item in parser.results:
      url = _unwrap_ddg_href(item["url"])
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
