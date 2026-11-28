"""Transport seam for the LLM gateway (plan §5.2).

The transport is the *only* component that talks to an endpoint:
`OpenAITransport` is the production implementation (any
OpenAI-compatible endpoint); tests use the offline `FakeLLM` double
from `tests/python/conftest.py`. The transport API is deliberately
narrow: `chat()` for text/JSON generation and `embed()` for vectors.
"""

import hashlib

__all__ = [
    "TransportError",
    "LLMTransport",
    "OpenAITransport",
    "FakeLLM",
]


class TransportError(RuntimeError):
  """Retryable transport-level failure (HTTP 429/5xx, timeouts, ...)."""


class LLMTransport:
  """Abstract transport: one instance per resolved stack entry."""

  def chat(self,
           prompt,
           system=None,
           temperature=None,
           max_tokens=None,
           json_mode=False):
    raise NotImplementedError

  def embed(self, text):
    raise NotImplementedError

  @property
  def model(self):
    raise NotImplementedError

  @property
  def base_url(self):
    raise NotImplementedError


class OpenAITransport(LLMTransport):
  """Production transport over the sync `openai.OpenAI` client."""

  def __init__(self,
               base_url,
               model,
               api_key=None,
               timeout_s=None,
               requests_per_minute=None,
               client=None):
    self._base_url = base_url
    self._model = model
    self._api_key = api_key
    self._timeout_s = timeout_s
    self._client = client
    if client is None:
      import openai

      self._client = openai.OpenAI(
          base_url=base_url,
          api_key=api_key or "not-needed",
          timeout=timeout_s,
          max_retries=0,  # retries live in the gateway, not the client
      )

  @property
  def model(self):
    return self._model

  @property
  def base_url(self):
    return self._base_url

  def chat(self,
           prompt,
           system=None,
           temperature=None,
           max_tokens=None,
           json_mode=False):
    messages = []
    if system:
      messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    kwargs = {}
    if temperature is not None:
      kwargs["temperature"] = temperature
    if max_tokens is not None:
      kwargs["max_tokens"] = max_tokens
    if json_mode:
      kwargs["response_format"] = {"type": "json_object"}
    try:
      response = self._client.chat.completions.create(model=self._model,
                                                      messages=messages,
                                                      **kwargs)
    except Exception as exc:  # openai emits many exception types
      raise TransportError(str(exc)) from exc
    return (response.choices[0].message.content or "")

  def embed(self, text):
    try:
      response = self._client.embeddings.create(model=self._model, input=text)
    except Exception as exc:
      raise TransportError(str(exc)) from exc
    return list(response.data[0].embedding)


class FakeLLM(LLMTransport):
  """Scripted offline double (plan §5.2 transport seam rules).

  - `queue(profile_name, payload)` scripts chat responses (or
    `TransportError` instances to exercise retries on purpose).
  - `queue_error(profile_name, error)` scripts transport failures.
  - `embed()` is deterministic: `sha256(text)` mapped into a fixed
    dimension — identical text yields identical vectors.
  - Every call is logged first, into `invocations`.
  """

  FAKE_DIM = 16

  def __init__(self, model="fake-model", base_url="fake://local"):
    self._model = model
    self._base_url = base_url
    self._queues = {}
    self.invocations = []

  @property
  def model(self):
    return self._model

  @property
  def base_url(self):
    return self._base_url

  def queue(self, profile_name, payload):
    self._queues.setdefault(profile_name, []).append(payload)

  def queue_error(self, profile_name, error):
    if not isinstance(error, Exception):
      error = TransportError(error)
    self._queues.setdefault(profile_name, []).append(error)

  def chat(self,
           prompt,
           system=None,
           temperature=None,
           max_tokens=None,
           json_mode=False):
    # Log first, then serve from the scripted queue (plan rule).
    self.invocations.append((self._model, hash(prompt) & 0xFFFF))
    queue = self._queues.setdefault(self._model, [])
    if not queue:
      # Unscripted calls are loud (§5.2): a silent canned response
      # would mask rotation/retry bugs in the gateway.
      raise TransportError(f"no scripted response queued for model {self._model!r}")
    item = queue.pop(0)
    if isinstance(item, Exception):
      raise item
    return item

  def embed(self, text):
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    scale = float(self.FAKE_DIM)
    return [digest[i] / scale for i in range(self.FAKE_DIM)]
