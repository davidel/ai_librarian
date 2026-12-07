"""Bright Data Web Scraper API handler: bearer header auth.

The serp zone answers synchronously, but can take tens of seconds
upstream; the read timeout is generous on purpose.
"""

from superproxy.handler import Handler
from superproxy.registry import register


@register
class BrightData(Handler):
  NAME = "brightdata"
  UPSTREAM = "https://api.brightdata.com"
  # Note: one word, no underscore between BRIGHT and DATA — matching the
  # AI_LIBRARIAN key table (ai_librarian.config.materialize._BACKEND_KEY_ENV).
  AUTH_ENV = "BRIGHTDATA_API_KEY"
  ALLOWED = (("request", ("POST",)),)
  TIMEOUT = (10.0, 60.0)
