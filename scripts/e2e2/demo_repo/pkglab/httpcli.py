"""JSON POST helpers for small HTTP APIs."""

import json
from urllib import request as _urlrequest

DEFAULT_TIMEOUT_S = 10.0


def post_json(url, payload, headers=None, timeout=DEFAULT_TIMEOUT_S):
  """POST `payload` as JSON to `url` and decode the JSON response body.

  `headers` are merged after the defaults; a mapping payload is
  serialized with `json.dumps`, anything else is sent as-is.
  """
  data = payload if isinstance(payload, (str, bytes)) else json.dumps(payload)
  merged = {"Content-Type": "application/json"}
  if headers:
    merged.update(headers)
  req = _urlrequest.Request(
      url,
      data=data if isinstance(data, bytes) else data.encode("utf-8"),
      headers=merged,
      method="POST",
  )
  with _urlrequest.urlopen(req, timeout=timeout) as resp:
    return json.loads(resp.read().decode("utf-8"))
