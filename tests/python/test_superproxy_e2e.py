"""End-to-end test: sandbox -> superproxy -> real search provider.

Opt-in only (CI has no network): set AI_LIBRARIAN_E2E_SUPERPROXY=1 and
run `python3 -m superproxy` availability locally. The test launches its
own proxy subprocess on a free port with a placeholder key, points the
ai_librarian websearch stack at it via `backend_urls`, and asserts the
full path works with no key in this process.

With a placeholder key the provider usually rejects the request; the
assertion accepts either real results or the provider's auth error
relayed back - both prove the request crossed proxy and provider and
came back. Point the proxy at real keys to see real results.
"""

import os
import socket
import subprocess
import sys
import time

import pytest

from ai_librarian import service
from ai_librarian.config.loader import load_config
from ai_librarian.websearch.http import RequestsHttp
from ai_librarian.websearch.search import HttpTransportError, WebSearch

pytestmark = pytest.mark.skipif(
    not os.environ.get("AI_LIBRARIAN_E2E_SUPERPROXY"),
    reason="opt-in e2e; needs local network and `tools/superproxy` on hand")


def _free_port():
  with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    return sock.getsockname()[1]


class _Superproxy:
  """Proxy subprocess lifecycle; the log file helps post-mortems."""

  def __init__(self, tmp_path):
    self.port = _free_port()
    self.log_path = tmp_path / "superproxy-e2e.log"
    env = dict(
        os.environ,
        PYTHONPATH=os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))),
            "tools",
            "superproxy",
        ),
        SERPER_API_KEY="e2e-placeholder-key",
        SUPERPROXY_PORT=str(self.port),
        SUPERPROXY_LOG_FILE=str(self.log_path),
    )
    self.proc = subprocess.Popen([sys.executable, "-m", "superproxy"],
                                 env=env,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
    self._wait_ready()

  def _wait_ready(self, timeout_s=10.0):
    import urllib.request

    deadline = time.monotonic() + timeout_s
    url = f"http://127.0.0.1:{self.port}/healthz"
    last_error = None
    while time.monotonic() < deadline:
      if self.proc.poll() is not None:
        raise RuntimeError("Superproxy exited during startup; "
                           f"log: {self.log_path}")
      try:
        with urllib.request.urlopen(url, timeout=1.0) as response:
          if response.status == 200:
            return
      except OSError as error:
        last_error = error
      time.sleep(0.1)
    raise RuntimeError(f"Superproxy not ready: {last_error}")

  def stop(self):
    self.proc.terminate()
    try:
      self.proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
      self.proc.kill()
      self.proc.wait()


@pytest.fixture
def superproxy(tmp_path):
  proxy = _Superproxy(tmp_path)
  yield proxy
  proxy.stop()


def test_search_via_proxy_without_keys(superproxy):
  config = load_config(
      environ={},
      overrides={
          "websearch": {
              "backends": ["serper"],
              "backend_urls": {
                  "serper": f"http://127.0.0.1:{superproxy.port}/serper/search",
              },
          }
      })
  searcher, fetch = service.websearch_services(config)
  backend = searcher._backends[0]
  assert backend._endpoint.endswith("/serper/search")
  # No key anywhere in this process: the placeholder is empty.
  assert backend._api_key == ""

  http = RequestsHttp(timeout_s=15.0)
  chain = WebSearch([type(backend)(http, "", endpoint=backend._endpoint)])
  # With a placeholder key serper either rejects the credential (401/403
  # relayed back) or returns an empty result set - both prove the round
  # trip: sandbox -> proxy -> serper -> back. A connection-level error
  # (DNS, refused) is the only real failure.
  try:
    results = chain.search("python http library", 3)
  except HttpTransportError as error:
    assert ("HTTP 401" in str(error) or "HTTP 403" in str(error) or
            "HTTP 400" in str(error)), str(error)
  else:
    assert isinstance(results, list)
    # Only with a real key in the proxy's env would results be
    # non-empty; the empty list is still a completed round trip.
    print(f"e2e: {len(results)} results via proxy")
