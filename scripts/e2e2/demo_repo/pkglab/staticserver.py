"""Tiny static-file server used in tests and local demos."""

import functools
from http import server as _server


def serve(directory, host="127.0.0.1", port=8765, handler_class=None):
  """Serve `directory` over HTTP and block until interrupted.

  Returns the bound (host, port). `handler_class` overrides the
  default partial-file handler for testing.
  """
  handler = handler_class or functools.partial(_server.SimpleHTTPRequestHandler,
                                               directory=str(directory))
  with _server.ThreadingTCPServer((host, port), handler) as httpd:
    try:
      httpd.serve_forever()
    except KeyboardInterrupt:
      pass
  return (host, port)
