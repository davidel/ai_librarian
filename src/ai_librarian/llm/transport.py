"""Transport seam for the LLM gateway.

The transport is the *only* component that talks to an endpoint:
`OpenAITransport` is the production implementation (any
OpenAI-compatible endpoint); tests use the offline `FakeLLM` double
from `tests/python/conftest.py`. The transport API is deliberately
narrow: `chat()` for text/JSON generation, `chat_with_tools()` for
single tool-calling rounds (the gateway owns the loop), and `embed()`
for vectors.

Why a separate transport layer: the gateway owns policy (rate limits,
model stack rotation, retries, corrective feedback) but must not own
the wire protocol. The transport owns the wire — HTTP requests, SSE
parsing, response shape — and returns plain dicts. This separation
means swapping endpoints (OpenAI -> Azure -> Ollama -> local llama.cpp)
is a config change, not a code change.

Transport contract:

  * `chat(messages, model, temperature, max_tokens, ...)` ->
      {"content": str|None, "tool_calls": [...]}
      Arguments are left as raw JSON strings; parsing is gateway
      policy.
  * `chat_with_tools(messages, tools, ...)` -> same shape; the
      gateway loops over tool calls until none remain.
  * `embed(text)` -> List[float] of the model's embedding width.

`FakeLLM` (test double) scripts responses per model from a queue;
unscripted calls raise loudly (a silent canned response would mask
rotation/retry bugs). `OpenAITransport` and `AzureOpenAITransport`
are the production implementations.
"""

import hashlib
import json

__all__ = [
    "TransportError",
    "LLMTransport",
    "OpenAITransport",
    "AzureOpenAITransport",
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

  def chat_with_tools(self, messages, tools, temperature=None, max_tokens=None):
    """One tool-calling round in OpenAI wire format.

    `messages` are OpenAI-format dicts (`role`/`content`, plus
    assistant `tool_calls` and `role=tool` results mid-loop); `tools`
    are OpenAI tool specs. Returns
    `{"content": str|None, "tool_calls": [{"id": str, "name": str,
    "arguments": str}]}` with arguments left as the raw JSON string —
    parsing and corrective feedback are gateway policy, not transport.
    """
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
               dimensions=None,
               client=None):
    self._base_url = base_url
    self._model = model
    self._api_key = api_key
    self._timeout_s = timeout_s
    self._dimensions = dimensions
    self._client = client
    if client is None:
      self._client = self._build_client(base_url, api_key)

  def _build_client(self, base_url, api_key):
    import openai

    return openai.OpenAI(
        base_url=base_url,
        api_key=api_key or "not-needed",
        timeout=self._timeout_s,
        max_retries=0,  # retries live in the gateway, not the client
    )

  @property
  def model(self):
    return self._model

  @property
  def base_url(self):
    return self._base_url

  @property
  def client(self):
    """The underlying SDK client (read-only, for diagnostics/tests)."""
    return self._client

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

  def chat_with_tools(self, messages, tools, temperature=None, max_tokens=None):
    kwargs = {}
    if temperature is not None:
      kwargs["temperature"] = temperature
    if max_tokens is not None:
      kwargs["max_tokens"] = max_tokens
    try:
      response = self._client.chat.completions.create(model=self._model,
                                                      messages=messages,
                                                      tools=tools,
                                                      **kwargs)
    except Exception as exc:  # openai emits many exception types
      raise TransportError(str(exc)) from exc
    message = response.choices[0].message
    calls = []
    for call in (message.tool_calls or []):
      calls.append({
          "id": call.id,
          "name": call.function.name,
          "arguments": call.function.arguments or "",
      })
    return {"content": message.content, "tool_calls": calls}

  def embed(self, text):
    kwargs = {}
    if self._dimensions is not None:
      kwargs["dimensions"] = self._dimensions
    try:
      response = self._client.embeddings.create(model=self._model, input=text, **kwargs)
    except Exception as exc:
      raise TransportError(str(exc)) from exc
    return list(response.data[0].embedding)


class AzureOpenAITransport(OpenAITransport):
  """Transport for classic Azure OpenAI endpoints.

  The chat/embeddings wire surface is identical to OpenAI-compat; only
  client construction differs (api-key header, `api_version`, and the
  deployment name passed as the `model`). The gateway/rotation/lane
  machinery is reused unchanged. Azure's v1 API
  (`https://<resource>.openai.azure.com/openai/v1/`) needs none of
  this — plain `OpenAITransport` with that base_url works.
  """

  def __init__(self,
               base_url,
               model,
               api_version=None,
               api_key=None,
               timeout_s=None,
               requests_per_minute=None,
               dimensions=None,
               client=None):
    self._api_version = api_version
    super().__init__(base_url,
                     model,
                     api_key=api_key,
                     timeout_s=timeout_s,
                     requests_per_minute=requests_per_minute,
                     dimensions=dimensions,
                     client=client)

  def _build_client(self, base_url, api_key):
    import openai

    kwargs = {
        "base_url": base_url,
        "api_version": self._api_version,
        "timeout": self._timeout_s,
        "max_retries": 0,  # retries live in the gateway, not the client
    }
    if api_key is not None:
      # An explicit key must not shadow the AZURE_OPENAI_API_KEY /
      # AZURE_OPENAI_AD_TOKEN env fallbacks (explicit beats env in the
      # SDK's credential resolution).
      kwargs["api_key"] = api_key
    return openai.AzureOpenAI(**kwargs)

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

  def chat_with_tools(self, messages, tools, temperature=None, max_tokens=None):
    kwargs = {}
    if temperature is not None:
      kwargs["temperature"] = temperature
    if max_tokens is not None:
      kwargs["max_tokens"] = max_tokens
    try:
      response = self._client.chat.completions.create(model=self._model,
                                                      messages=messages,
                                                      tools=tools,
                                                      **kwargs)
    except Exception as exc:  # openai emits many exception types
      raise TransportError(str(exc)) from exc
    message = response.choices[0].message
    calls = []
    for call in (message.tool_calls or []):
      calls.append({
          "id": call.id,
          "name": call.function.name,
          "arguments": call.function.arguments or "",
      })
    return {"content": message.content, "tool_calls": calls}

  def embed(self, text):
    kwargs = {"model": self._model, "input": text}
    # Optional Matryoshka-style truncation: some models return fewer
    # dimensions when asked (e.g. 2048-dim model serving 1024-wide
    # vectors). None means "whatever the model defaults to".
    if self._dimensions is not None:
      kwargs["dimensions"] = self._dimensions
    try:
      response = self._client.embeddings.create(**kwargs)
    except Exception as exc:
      raise TransportError(str(exc)) from exc
    return list(response.data[0].embedding)


class FakeLLM(LLMTransport):
  """Scripted offline double for tests.

  - `queue(profile_name, payload)` scripts chat responses (or
    `TransportError` instances to exercise retries on purpose). A
    plain string is a text answer; a dict scripts a `chat_with_tools`
    round (`content`, `tool_calls` list of
    `{"id", "name", "arguments"}`).
  - `chat()` invocations are logged as
    `(model, prompt_hash, max_tokens)`; `chat_with_tools()` logs
    `(model, messages_hash)` — so tests can assert wire arguments
    (e.g. the escalating max_tokens cap) without poking private state.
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
    # Log first, then serve from the scripted queue.
    self.invocations.append((self._model, hash(prompt) & 0xFFFF, max_tokens))
    item = self._next_scripted()
    if isinstance(item, str):
      return item
    # chat() serves text/JSON only: a scripted tool round here is a
    # test bug and must be loud, not silently coerced.
    raise TransportError(
        f"The chat() call got a scripted tool round for model {self._model!r};"
        " use chat_with_tools() or queue a string")

  def chat_with_tools(self, messages, tools, temperature=None, max_tokens=None):
    self.invocations.append(
        (self._model, hash(json.dumps(messages, sort_keys=True, default=str)) & 0xFFFF))
    item = self._next_scripted()
    if isinstance(item, str):
      # A plain string scripts a final text answer (no tool calls);
      # the same queue serves both call paths.
      return {"content": item, "tool_calls": []}
    if isinstance(item, dict):
      content = item.get("content")
      calls = item.get("tool_calls", [])
      if content is None and not calls:
        raise TransportError(f"Scripted tool round needs 'content' or 'tool_calls'"
                             f" for model {self._model!r}")
      return {"content": content, "tool_calls": list(calls)}
    raise TransportError(
        f"Scripted payload must be str or dict for model {self._model!r}")

  def _next_scripted(self):
    queue = self._queues.setdefault(self._model, [])
    if not queue:
      # Unscripted calls are loud: a silent canned response
      # would mask rotation/retry bugs in the gateway.
      raise TransportError(f"No scripted response queued for model {self._model!r}")
    item = queue.pop(0)
    if isinstance(item, Exception):
      raise item
    return item

  def embed(self, text):
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    scale = float(self.FAKE_DIM)
    return [digest[i] / scale for i in range(self.FAKE_DIM)]
