"""Serper.dev handler: key rides in the X-API-KEY header."""

from superproxy.handler import Handler
from superproxy.registry import register


@register
class Serper(Handler):
  name = "serper"
  upstream = "https://google.serper.dev"
  auth_env = "SERPER_API_KEY"
  ALLOWED = (("search", ("POST",)),)
  timeout = (10.0, 30.0)

  def auth_headers(self):
    return {"X-API-KEY": self._key}
