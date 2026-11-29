"""Brave Search handler: key rides in the X-Subscription-Token header."""

from superproxy.handler import Handler
from superproxy.registry import register


@register
class Brave(Handler):
  name = "brave"
  upstream = "https://api.search.brave.com"
  auth_env = "BRAVE_API_KEY"
  ALLOWED = (
      ("res/search", ("GET",)),
      ("res/suggest", ("GET",)),
  )
  timeout = (10.0, 30.0)

  def auth_headers(self):
    return {"X-Subscription-Token": self._key}
