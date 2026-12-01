"""Capability shim: split chat/embed lanes for e2e runs.

Temporary F1 workaround: a profile has a single base_url/model stack
that the gateway shares between chat and embeddings, so one
OpenAI-compatible endpoint is faked here whose lanes split:

  /v1/chat/completions -> <chat-upstream>/chat/completions
                          (model slug passes through; superproxy injects
                          the provider key server-side)
  /v1/embeddings       -> <embed-upstream>/api/embed?model=<embed-model>

Slated for deletion once per-lane embedding routing ships natively
(see docs/EMBEDDING_REVISION.md, "A-side note").

Free-tier discipline: the chat lane is globally capped (sliding window,
blocking wait) regardless of how many models the caller's rotation
stack carries, because :free quotas are per-key, not per-model.
"""

import argparse
import json
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SETTINGS = {
    "listen": "127.0.0.1:18622",
    "chat_upstream": "http://172.17.0.1:9400/openrouter",
    "embed_upstream": "http://172.17.0.1:35503",
    "embed_model": "nomic-embed-text",
    "rpm": 40,
}

_chat_window = deque()
_chat_lock = threading.Lock()


def _acquire_chat_slot():
  with _chat_lock:
    now = time.time()
    while _chat_window and now - _chat_window[0] >= 60.0:
      _chat_window.popleft()
    if len(_chat_window) >= SETTINGS["rpm"]:
      return False
    _chat_window.append(now)
    return True


class Handler(BaseHTTPRequestHandler):

  def _read_body(self):
    length = int(self.headers.get("Content-Length") or 0)
    return self.rfile.read(length) if length else b""

  def _send_json(self, code, payload):
    raw = json.dumps(payload).encode("utf-8")
    self.send_response(code)
    self.send_header("Content-Type", "application/json")
    self.send_header("Content-Length", str(len(raw)))
    self.end_headers()
    self.wfile.write(raw)

  def do_GET(self):
    if self.path.rstrip("/").endswith("/models"):
      self._send_json(200, {
          "object": "list",
          "data": [{
              "id": "shim-lane-split",
              "object": "model",
          }],
      })
    else:
      self._send_json(404, {"error": {"message": "not found"}})

  def do_POST(self):
    if self.path.endswith("/chat/completions"):
      self._relay_chat()
    elif self.path.endswith("/embeddings"):
      self._relay_embed()
    else:
      self._send_json(404, {"error": {"message": "not found"}})

  def _relay_chat(self):
    body = self._read_body()
    model = "?"
    try:
      model = json.loads(body).get("model", "?")
    except ValueError:
      pass
    if not _acquire_chat_slot():
      print(f"[shim] RATE 429 model={model}", flush=True)
      self._send_json(429, {"error": {"message": "shim chat rate limit exceeded"}})
      return
    url = SETTINGS["chat_upstream"].rstrip("/") + "/chat/completions"
    request = urllib.request.Request(url,
                                     data=body,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
    started = time.time()
    try:
      with urllib.request.urlopen(request, timeout=300) as response:
        raw = response.read()
      print(f"[shim] CHAT 200 model={model} {time.time() - started:.2f}s", flush=True)
      self._send_json(200, json.loads(raw))
    except urllib.error.HTTPError as error:
      print(f"[shim] CHAT {error.code} model={model}", flush=True)
      self._send_json(error.code, {"error": {"message": str(error.reason)}})
    except Exception as error:  # transport-level: surface to the gateway
      print(f"[shim] CHAT ERR model={model}: {error}", flush=True)
      self._send_json(502, {"error": {"message": str(error)}})

  def _relay_embed(self):
    body = self._read_body()
    try:
      payload = json.loads(body)
    except ValueError:
      self._send_json(400, {"error": {"message": "bad json"}})
      return
    # The embed lane has exactly one model; the profile's stack slugs
    # are chat-only, so force the local embedder regardless.
    payload["model"] = SETTINGS["embed_model"]
    url = SETTINGS["embed_upstream"].rstrip("/") + "/api/embed"
    request = urllib.request.Request(url,
                                     data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
    started = time.time()
    try:
      with urllib.request.urlopen(request, timeout=120) as response:
        raw = response.read()
      print(f"[shim] EMBED 200 {time.time() - started:.2f}s", flush=True)
    except Exception as error:
      print(f"[shim] EMBED ERR: {error}", flush=True)
      self._send_json(502, {"error": {"message": str(error)}})
      return
    outer = json.loads(raw)
    # Ollama /api/embed: {"embeddings": [[float, ...], ...]} — vectors
    # directly, one per input, same order. Re-key to the OpenAI shape.
    vectors = outer if isinstance(outer, list) else outer.get("embeddings", [])
    self._send_json(
        200, {
            "object": "list",
            "data": [{
                "object": "embedding",
                "embedding": list(vector),
                "index": i
            } for i, vector in enumerate(vectors)],
            "model": SETTINGS["embed_model"],
        })


def main():
  parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
  parser.add_argument("--listen", default=SETTINGS["listen"])
  parser.add_argument("--chat-upstream", default=SETTINGS["chat_upstream"])
  parser.add_argument("--embed-upstream", default=SETTINGS["embed_upstream"])
  parser.add_argument("--embed-model", default=SETTINGS["embed_model"])
  parser.add_argument("--rpm", type=int, default=SETTINGS["rpm"])
  args = parser.parse_args()
  SETTINGS.update(listen=args.listen,
                  chat_upstream=args.chat_upstream,
                  embed_upstream=args.embed_upstream,
                  embed_model=args.embed_model,
                  rpm=args.rpm)
  host, port = args.listen.rsplit(":", 1)
  server = ThreadingHTTPServer((host, int(port)), Handler)
  print(
      f"[shim] listening on {args.listen}"
      f" (chat -> {SETTINGS['chat_upstream']} @ {SETTINGS['rpm']}/min,"
      f" embed -> {SETTINGS['embed_upstream']}"
      f" model={SETTINGS['embed_model']})",
      flush=True)
  server.serve_forever()


if __name__ == "__main__":
  main()
