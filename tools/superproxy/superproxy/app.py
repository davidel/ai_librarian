"""The superproxy Flask app: dispatch, relay, and the security invariants.

Invariants enforced here, each covered by a named test:

- Client headers are never forwarded upstream; only handler-injected
  auth plus content negotiation leaves this process.
- Redirects are never followed: a 3xx from upstream is relayed as-is,
  so injected auth can never be replayed against a redirected host.
- If the injected key ever shows up in a response body (for example an
  upstream error echoing the request), it is scrubbed before relay.
- Nothing about request or response bodies is logged; only handler,
  path, status, latency, and byte counts.
- Unknown handler, disallowed path, disabled handler, and malformed
  body are all the same indistinguishable 404.
"""

import os
import time

import httpx
from flask import Flask, Response, current_app, request

import superproxy.handlers
from superproxy.registry import build_registry

assert superproxy.handlers.HANDLERS_LOADED, "handler modules failed to import"

_RELAYED_RESPONSE_HEADERS = ("content-type", "location", "retry-after")


def _upstream_timeout(handler):
  """The httpx.Timeout for one upstream relay.

  Handler.TIMEOUT is the (connect/pool, read/write) pair in seconds.
  SUPERPROXY_CONNECT_TIMEOUT_S overrides the connect and pool slots
  and SUPERPROXY_READ_TIMEOUT_S the read and write slots; each is
  resolved per request (cheap), so a deployment can retune them
  without restarting code changes. Malformed or non-positive values
  fail the relay loudly (500) at the point of use instead of silently
  falling back.
  """
  connect, read = handler.TIMEOUT
  connect_raw = os.environ.get("SUPERPROXY_CONNECT_TIMEOUT_S", "")
  if connect_raw:
    try:
      connect = float(connect_raw)
    except ValueError:
      raise ValueError(f"Invalid float for SUPERPROXY_CONNECT_TIMEOUT_S: "
                       f"{connect_raw!r}") from None
    if connect <= 0:
      raise ValueError(f"The SUPERPROXY_CONNECT_TIMEOUT_S must be positive: "
                       f"{connect_raw!r}")
  read_raw = os.environ.get("SUPERPROXY_READ_TIMEOUT_S", "")
  if read_raw:
    try:
      read = float(read_raw)
    except ValueError:
      raise ValueError(f"Invalid float for SUPERPROXY_READ_TIMEOUT_S: "
                       f"{read_raw!r}") from None
    if read <= 0:
      raise ValueError(f"The SUPERPROXY_READ_TIMEOUT_S must be positive: "
                       f"{read_raw!r}")
  return httpx.Timeout(connect, read=read, write=read, pool=connect)


def create_app(env=None):
  """Build the app with handlers resolved against `env` (os.environ
  by default). Disabled handlers are announced loudly but only 404
  at use — one missing key must not take the proxy down.
  """
  env = env if env is not None else os.environ
  enabled, disabled = build_registry(env)
  app = Flask("superproxy")
  app.config["SUPERPROXY_ENABLED"] = enabled
  for name, reason in disabled:
    app.logger.warning("superproxy: handler %r disabled (%s)", name, reason)
  app.logger.info("superproxy: serving handlers %s", sorted(enabled))

  app.config["SUPERPROXY_CLIENT"] = httpx.Client()

  @app.route("/healthz")
  def healthz():
    return {"handlers": sorted(enabled)}, 200

  @app.route("/<handler_name>/<path:rest>", methods=["GET", "POST", "PUT", "DELETE"])
  def relay(handler_name, rest):
    handler = enabled.get(handler_name)
    if handler is None or not handler.allows(rest, request.method):
      return _not_found()
    started = time.monotonic()
    body = request.get_data() or None
    try:
      method, url, headers, content = handler.build_upstream_request(
          request.method, rest, body, request.content_type)
    except ValueError:
      # Malformed body for a body-injecting handler. Same 404 as
      # everything else: no hint about what exists.
      return _not_found()
    client = current_app.config["SUPERPROXY_CLIENT"]
    if request.query_string:
      url = f"{url}?{request.query_string.decode('latin-1')}"
    timeout = _upstream_timeout(handler)
    try:
      upstream = client.request(method,
                                url,
                                headers=headers,
                                content=content,
                                timeout=timeout,
                                follow_redirects=False)
    except httpx.HTTPError as error:
      app.logger.warning("upstream %s/%s failed: %s", handler_name, rest,
                         error.__class__.__name__)
      return _bad_gateway()
    response = _relay(upstream, handler)
    # Access line: route identity and sizes only, never bodies.
    app.logger.info(
        "%s/%s %s -> %s sent=%d recv=%d %.1fms",
        handler_name,
        rest,
        request.method,
        upstream.status_code,
        len(content) if content else 0,
        len(upstream.content or b""),
        (time.monotonic() - started) * 1000.0,
    )
    return response

  return app


def _relay(upstream, handler):
  """Upstream httpx response -> Flask response, keys scrubbed."""
  status = upstream.status_code
  body = upstream.content or b""
  key = handler.key_bytes()
  if key and key in body:
    body = body.replace(key, b"***")
  out_headers = {
      name: value
      for name, value in upstream.headers.items()
      if name.lower() in _RELAYED_RESPONSE_HEADERS
  }
  return Response(body, status=status, headers=out_headers)


def _not_found():
  return Response('{"error": "not found"}',
                  status=404,
                  headers={"Content-Type": "application/json"})


def _bad_gateway():
  return Response('{"error": "upstream unreachable"}',
                  status=502,
                  headers={"Content-Type": "application/json"})


def _build_arg_parser():
  import argparse

  parser = argparse.ArgumentParser(
      prog="superproxy",
      description="Auth-injecting proxy for keyed LLM and search APIs. "
      "Keys are read from the environment only, never from argv or "
      "files.")
  parser.add_argument("--bind",
                      default=os.environ.get("SUPERPROXY_BIND", "127.0.0.1"),
                      help="interface to bind (env SUPERPROXY_BIND)")
  parser.add_argument("--port",
                      type=int,
                      default=int(os.environ.get("SUPERPROXY_PORT", "9400")),
                      help="port to bind (env SUPERPROXY_PORT)")
  parser.add_argument("--log-level",
                      default=os.environ.get("SUPERPROXY_LOG_LEVEL", "info"),
                      help="log level: spam|verbose|debug0..3|debug|info|warning|error "
                      "(env SUPERPROXY_LOG_LEVEL)")
  parser.add_argument("--log-file",
                      default=os.environ.get("SUPERPROXY_LOG_FILE") or None,
                      help="optional log file in addition to stderr "
                      "(env SUPERPROXY_LOG_FILE)")
  parser.add_argument("--list-handlers",
                      action="store_true",
                      help="print enabled/disabled handlers for the "
                      "current environment and exit")
  return parser


def main(argv=None):
  import logging

  from superproxy.logging_setup import setup_logging
  from superproxy.registry import build_registry
  known = _build_arg_parser().parse_args(argv)
  if known.list_handlers:
    enabled, disabled = build_registry(os.environ)
    for name in sorted(enabled):
      print(f"enabled:  {name}")
    for name, reason in disabled:
      print(f"disabled: {name} ({reason})")
    return 0
  setup_logging(log_level=known.log_level, log_file=known.log_file)
  # werkzeug's startup banner carries ANSI escapes and would leak them
  # into the optional log file; the access lines we care about are our
  # own.
  logging.getLogger("werkzeug").setLevel(logging.ERROR)
  app = create_app()
  app.run(host=known.bind, port=known.port, threaded=True)
  return 0


if __name__ == "__main__":
  main()
