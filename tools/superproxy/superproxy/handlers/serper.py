"""Serper.dev handler: key rides in the X-API-KEY header."""

from superproxy.handler import Handler
from superproxy.registry import register


@register
class Serper(Handler):
  NAME = "serper"
  UPSTREAM = "https://google.serper.dev"
  AUTH_ENV = "SERPER_API_KEY"
  ALLOWED = (("search", ("POST",)),)
  TIMEOUT = (10.0, 30.0)

  def auth_headers(self):
    return {"X-API-KEY": self._key}
