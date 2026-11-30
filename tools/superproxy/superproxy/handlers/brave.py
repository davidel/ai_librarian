"""Brave Search handler: key rides in the X-Subscription-Token header."""

from superproxy.handler import Handler
from superproxy.registry import register


@register
class Brave(Handler):
  NAME = "brave"
  UPSTREAM = "https://api.search.brave.com"
  AUTH_ENV = "BRAVE_API_KEY"
  ALLOWED = (
      ("res/search", ("GET",)),
      ("res/suggest", ("GET",)),
  )
  TIMEOUT = (10.0, 30.0)

  def auth_headers(self):
    return {"X-Subscription-Token": self._key}
