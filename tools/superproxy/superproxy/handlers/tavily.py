"""Tavily handler: the key rides in the JSON body's ``api_key`` field.

The client body is parsed, the field overwritten, and the result
re-serialized; a malformed body is a 404 at the app layer, never a
partial forward.
"""

import json

from superproxy.handler import Handler
from superproxy.registry import register


@register
class Tavily(Handler):
  name = "tavily"
  upstream = "https://api.tavily.com"
  auth_env = "TAVILY_API_KEY"
  ALLOWED = (("search", ("POST",)),)
  timeout = (10.0, 30.0)

  def transform_body(self, body, content_type):
    if "json" not in (content_type or "") or not body:
      raise ValueError("tavily requires a JSON body")
    payload = json.loads(body)
    if not isinstance(payload, dict):
      raise ValueError("tavily body must be a JSON object")
    payload["api_key"] = self._key
    content = json.dumps(payload).encode("utf-8")
    return {"Content-Type": "application/json"}, content
