"""SSRF-guarded URL fetching: HTML | PDF | plain text.

`fetch_url` validates every hop through the SSRF guard (redirects are
followed explicitly, one validated hop at a time), then extracts text
by content type: stdlib HTML parsing for `text/html`, `pypdf` for
PDF, UTF-8 passthrough for other text types. Output is plain text
truncated at `max_chars` — the shape the tool loop feeds back to the
model.
"""

import io
import logging
from html.parser import HTMLParser
from urllib.parse import urljoin

from ai_librarian.websearch.guard import guard_url
from ai_librarian.websearch.http import HttpTransportError

__all__ = ["FetchError", "fetch_url"]

_LOG = logging.getLogger("ai_librarian.websearch")

_MAX_REDIRECT_HOPS = 4

# Content types we are willing to parse. Everything else is rejected
# outright (binaries the LLM cannot read, and zips/executables above
# all). PDF is handled before this list because its type sits under
# `application/`.
_ALLOWED_TEXT_PREFIXES = ("text/", "application/xhtml", "application/json",
                          "application/xml")

_USER_AGENT = "ai-librarian-websearch/0.1"


class FetchError(RuntimeError):
  """Fetch failed after guard validation (network, HTTP, parse)."""


class _TextExtractor(HTMLParser):
  """Minimal HTML-to-text: visible text with block-ish newlines.

  `<script>` and `<style>` bodies are skipped entirely; block-level
  tags emit newlines so paragraphs survive extraction.
  """

  _SKIP = ("script", "style")
  _BREAKS = ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr")

  def __init__(self):
    super().__init__(convert_charrefs=True)
    self.chunks = []
    self._skipping = 0

  def handle_starttag(self, tag, attrs):
    if tag in self._SKIP:
      self._skipping += 1
    elif tag in self._BREAKS:
      self.chunks.append("\n")

  def handle_endtag(self, tag):
    if tag in self._SKIP and self._skipping:
      self._skipping -= 1

  def handle_data(self, data):
    if not self._skipping and data.strip():
      self.chunks.append(data)


def _html_to_text(content):
  parser = _TextExtractor()
  try:
    parser.feed(content.decode("utf-8", errors="replace"))
    parser.close()
  except Exception as exc:  # malformed HTML must not crash a run
    raise FetchError(f"HTML parse failed: {exc}") from exc
  lines = ("".join(parser.chunks)).splitlines()
  cleaned = [line.strip() for line in lines]
  return "\n".join(line for line in cleaned if line)


def _pdf_to_text(content, max_chars):
  try:
    from pypdf import PdfReader
  except ImportError as exc:
    raise FetchError(f"pypdf not importable: {exc}") from exc
  try:
    reader = PdfReader(io.BytesIO(content))
    pages = [page.extract_text() or "" for page in reader.pages]
  except Exception as exc:
    raise FetchError(f"PDF parse failed: {exc}") from exc
  return "\n".join(pages)[:max_chars]


def _extract_text(url, content_type, content, max_chars):
  if content_type.startswith("application/pdf") or url.lower().endswith(".pdf"):
    return _pdf_to_text(content, max_chars)
  if content_type and not content_type.startswith(_ALLOWED_TEXT_PREFIXES):
    raise FetchError(f"content type {content_type!r} not supported for {url}")
  if content_type.startswith("text/html"):
    text = _html_to_text(content)
  else:
    text = content.decode("utf-8", errors="replace")
  if len(text) > max_chars:
    return text[:max_chars] + "\n[truncated]"
  return text


def fetch_url(http, url, max_chars=24000):
  """Guard, fetch, extract, truncate — in that order.

  Every hop is re-validated: an initial URL pointing at the public
  internet does not license its redirects to stray into private
  space. Raises `FetchGuardError` for rejected URLs (never fetch,
  never retry) and `FetchError` for network, HTTP, or parse failures.
  Returns extracted plain text, possibly empty.
  """
  current = url
  for _hop in range(_MAX_REDIRECT_HOPS + 1):
    guard_url(current)
    try:
      response = http.request(
          "GET",
          current,
          headers={
              "User-Agent": _USER_AGENT,
              "Accept": "text/html, application/pdf, text/*; q=0.5, */*; q=0.1"
          })
    except HttpTransportError as exc:
      raise FetchError(f"{current}: {exc}") from exc
    if response.status in (301, 302, 303, 307, 308):
      location = response.headers.get("location")
      if not location:
        raise FetchError(f"redirect from {current} without a Location header")
      current = urljoin(current, location)
      _LOG.debug("following redirect to %s", current)
      continue
    if response.status != 200:
      raise FetchError(f"HTTP {response.status} from {current}")
    content_type = (response.headers.get("content-type") or "").strip().lower()
    return _extract_text(current, content_type, response.content, max_chars)
  raise FetchError(f"more than {_MAX_REDIRECT_HOPS} redirects from {url}")
