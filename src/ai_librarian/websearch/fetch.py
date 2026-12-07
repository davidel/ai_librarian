"""SSRF-guarded URL fetching: HTML | PDF | plain text.

`fetch_url` validates every hop through the SSRF guard (redirects are
followed explicitly, one validated hop at a time), then extracts text
by content type. HTML extraction is BeautifulSoup over lxml — robust
on malformed real-world markup, with `UnicodeDammit` charset
detection. PDF extraction via `pypdf` keeps chatty's feature set:
encrypted-PDF detection, per-page markers, OCR fallback for scanned
files. Plain text passes through. The guard rejects private IP ranges,
localhost, and link-local addresses — no request to
`http://169.254.169.254` (IMDS) or `http://localhost:...` ever escapes.

Data flow:

  url -> SSRF guard (validate host, reject private/link-local)
  -> follow redirects (max _MAX_REDIRECT_HOPS, each hop validated)
  -> HTTP response -> content-type sniff
    - text/html: BeautifulSoup/lxml extract visible text
    - application/pdf: pypdf per-page extraction, OCR fallback
    - text/*: pass through as-is
  -> truncate to max_chars -> return plain text

Why validate every hop, not just the first URL: an attacker-controlled
server could redirect from a benign `https://example.com` to
`http://169.254.169.254/latest/meta-data/`. Validating only the
initial URL would let the SSRF through on hop 2. Each redirect hop is
independently validated against the same private-IP/link-local blocklist.

Why `max_chars`: websearch results can be huge pages; truncation bounds
memory and keeps prompt sizes manageable for the LLM gate.
validation, redirect re-validation, size caps, content-type
rejection) is what chatty never needed: its URLs were
operator-provided; ours are LLM-invented.
"""

import io
import logging
import re
import shutil
from urllib.parse import urljoin

from bs4 import BeautifulSoup, UnicodeDammit

from ai_librarian.websearch.guard import guard_url
from ai_librarian.websearch.http import HttpTransportError, browser_headers

__all__ = ["FetchError", "fetch_url"]

_LOG = logging.getLogger(__name__)

_MAX_REDIRECT_HOPS = 4
_OCR_MAX_PAGES = 5

_ALLOWED_TEXT_PREFIXES = ("text/", "application/xhtml", "application/json",
                          "application/xml")

_BLOCK_TAGS = ("p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table",
               "ul", "ol")


class FetchError(RuntimeError):
  """Fetch failed after guard validation (network, HTTP, parse)."""


def _html_to_text(content, content_type):
  """Visible text with paragraph blank lines, scripts/styles dropped.

  lxml's recovery parser handles the malformed markup real pages
  actually contain; `UnicodeDammit` sniffs the charset (declared or
  guessed) instead of assuming UTF-8. Block elements emit blank lines
  so paragraphs survive, mirroring chatty's extractor.
  """
  dammit = UnicodeDammit(content,
                         known_definite_encodings=_declared_charset(content_type),
                         is_html=True)
  markup = dammit.unicode_markup or ""
  soup = BeautifulSoup(markup, "lxml")
  for ignored in soup(("script", "style")):
    ignored.decompose()
  for br in soup.find_all("br"):
    br.replace_with(soup.new_string("\n"))
  for tag in soup.find_all(_BLOCK_TAGS):
    tag.insert_after(soup.new_string("\n\n"))
  text = soup.get_text()
  lines = []
  for raw_line in text.splitlines():
    stripped = raw_line.strip()
    if stripped:
      lines.append(stripped)
    elif lines and lines[-1] != "":
      lines.append("")
  return "\n".join(lines).strip()


def _declared_charset(content_type):
  match = re.search(r"charset=([a-z0-9_:-]+)", content_type or "", re.IGNORECASE)
  return [match.group(1)] if match else []


def _pdf_to_text(content, max_chars):
  """pypdf extraction with chatty's feature set.

  Encrypted PDFs raise explicitly; pages join with `--- Page N ---`
  markers so the model can cite locations; a text-less PDF is assumed
  scanned and falls to the OCR path.
  """
  try:
    from pypdf import PdfReader
  except ImportError as exc:
    raise FetchError(f"The pypdf module is not importable: {exc}") from exc
  try:
    reader = PdfReader(io.BytesIO(content))
    if reader.is_encrypted:
      raise FetchError("The requested PDF is password-protected or encrypted")
    pages_text = []
    for index, page in enumerate(reader.pages):
      page_text = page.extract_text()
      if page_text and page_text.strip():
        pages_text.append(f"--- Page {index + 1} ---\n{page_text.strip()}")
    full_text = "\n\n".join(pages_text).strip()
    if not full_text:
      full_text = _ocr_fallback(content)
    return full_text[:max_chars]
  except FetchError:
    raise
  except Exception as exc:
    raise FetchError(f"PDF parse failed: {exc}") from exc


def _ocr_fallback(content):
  """OCR for scanned PDFs, exactly when chatty's would fire.

  All OCR dependencies are optional: without them the result is an
  explicit info string (never an error, never silent emptiness), so
  the tool-loop feedback tells the model why extraction failed.
  """
  if not shutil.which("tesseract") or not shutil.which("pdftoppm"):
    return ("[Info: PDF contains no extractable text. Scanned PDF detected,"
            " but tesseract or pdftoppm is missing. Skipping OCR.]")
  try:
    import pdf2image
    import pytesseract
  except ImportError:
    return ("[Info: PDF contains no extractable text. Scanned PDF detected,"
            " but pdf2image or pytesseract is not installed. Skipping OCR.]")
  try:
    images = pdf2image.convert_from_bytes(content, last_page=_OCR_MAX_PAGES)
    ocr_pages = []
    for index, image in enumerate(images):
      text = pytesseract.image_to_string(image)
      if text.strip():
        ocr_pages.append(f"--- Page {index + 1} (OCR) ---\n{text.strip()}")
    if ocr_pages:
      return "\n\n".join(ocr_pages)
    return ("[Info: PDF contains no extractable text. OCR was unable to"
            " parse any text content.]")
  except Exception as exc:
    return f"[Error running OCR fallback: {exc}]"


def _plain_text(content, content_type):
  """Plain-text passthrough with charset honoring (UnicodeDammit)."""
  dammit = UnicodeDammit(content,
                         known_definite_encodings=_declared_charset(content_type))
  return dammit.unicode_markup or ""


def _extract_text(url, content_type, content, max_chars):
  if content_type.startswith("application/pdf") or url.lower().endswith(".pdf"):
    return _pdf_to_text(content, max_chars)
  if content_type and not content_type.startswith(_ALLOWED_TEXT_PREFIXES):
    raise FetchError(f"Content type {content_type!r} not supported for {url}")
  if content_type.startswith("text/html") or content_type.startswith(
      "application/xhtml"):
    text = _html_to_text(content, content_type)
  else:
    text = _plain_text(content, content_type)
  if len(text) > max_chars:
    return (text[:max_chars] + f"\n\n[WARNING: URL content truncated. Total length:"
            f" {len(text)} characters.]")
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
      # Key-less direct fetches answer selectively to real-browser
      # header fingerprints; the Accept chain negotiates the HTML/PDF/
      # text types _extract_text handles.
      response = http.request(
          "GET",
          current,
          headers=browser_headers(
              accept=("text/html,application/xhtml+xml,application/pdf,"
                      "text/*;q=0.5,*/*;q=0.1")))
    except HttpTransportError as exc:
      raise FetchError(f"{current}: {exc}") from exc
    if response.status in (301, 302, 303, 307, 308):
      location = response.headers.get("location")
      if not location:
        raise FetchError(f"Redirect from {current} without a Location header")
      current = urljoin(current, location)
      _LOG.debug("Following redirect to %s", current)
      continue
    if response.status != 200:
      raise FetchError(f"HTTP {response.status} from {current}")
    content_type = (response.headers.get("content-type") or "").strip().lower()
    return _extract_text(current, content_type, response.content, max_chars)
  raise FetchError(f"More than {_MAX_REDIRECT_HOPS} redirects from {url}")
