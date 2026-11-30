"""LLM gateway: rate limiting, stack rotation, JSON enforcement.

Sync implementation: a thread-safe token-bucket rate
limiter per endpoint, a bounded concurrency gate per profile, and a
model stack walked left-to-right with a cool-off on failure and
primary re-promotion after the cool-off expires. Structured-output
calls retry malformed JSON up to 3 times with corrective feedback,
wrapping prompts for raw JSON (no code fences) so weak local models
stay usable.
"""

import json
import threading
import time

from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from ai_librarian.llm.transport import OpenAITransport, TransportError

__all__ = [
    "GatewayError",
    "LLMGateway",
    "RateLimiter",
]

JSON_RETRY_LIMIT = 3
COOL_OFF_S = 60.0
RETRY_MIN_WAIT_S = 1.0
RETRY_MAX_WAIT_S = 10.0


class GatewayError(RuntimeError):
  """All stack entries failed (transport or schema), after retries."""


class RateLimiter:
  """Thread-safe minimum-interval limiter (`requests_per_minute`)."""

  def __init__(self, requests_per_minute):
    self._min_interval = (0.0 if not requests_per_minute or requests_per_minute <= 0
                          else 60.0 / float(requests_per_minute))
    self._lock = threading.Lock()
    self._next_slot = 0.0

  def acquire(self):
    if self._min_interval <= 0.0:
      return
    while True:
      with self._lock:
        now = time.monotonic()
        wait_for = self._next_slot - now
        if wait_for <= 0.0:
          self._next_slot = max(now, self._next_slot) + self._min_interval
          return
      time.sleep(wait_for)


def _is_transport_error(exc):
  return isinstance(exc, TransportError)


class _StackEntry:
  """Runtime state for one resolved model stack entry."""

  def __init__(self, profile, entry, transport):
    self.entry = entry
    self.transport = transport
    self.rate_limiter = RateLimiter(entry.requests_per_minute or
                                    profile.requests_per_minute)
    self.cool_off_until = 0.0


class LLMGateway:
  """Facade for chat/embed/JSON calls over a profile's model stack.

  One gateway per profile (`indexer_llm`, `query_llm`). Stack entries
  are tried left-to-right; a failing entry cools off for `COOL_OFF_S`
  and the primary is re-promoted automatically once the cool-off
  expires. Transport errors retry with exponential backoff (tenacity)
  before rotating to the next entry.
  """

  def __init__(self,
               profile,
               transports=None,
               cool_off_s=None,
               retry_min_wait_s=None,
               retry_max_wait_s=None):
    self._profile = profile
    self._cool_off_s = COOL_OFF_S if cool_off_s is None else cool_off_s
    self._retry_min_wait_s = (RETRY_MIN_WAIT_S
                              if retry_min_wait_s is None else retry_min_wait_s)
    self._retry_max_wait_s = (RETRY_MAX_WAIT_S
                              if retry_max_wait_s is None else retry_max_wait_s)
    self._lock = threading.Lock()
    self._concurrency = threading.Semaphore(max(1, profile.max_concurrency))
    if transports is None:
      transports = [
          OpenAITransport(
              base_url=entry.base_url,
              model=entry.model,
              api_key=entry.api_key,
              timeout_s=entry.timeout_s,
              requests_per_minute=entry.requests_per_minute,
          ) for entry in profile.stack
      ]
    if len(transports) != len(profile.stack):
      raise GatewayError(
          f"Transports ({len(transports)}) must match stack entries ({len(profile.stack)})"
      )
    self._entries = [
        _StackEntry(profile, entry, transport)
        for entry, transport in zip(profile.stack, transports, strict=False)
    ]

  # ------------------------------------------------------------- helpers ---
  def _pick_entry(self, start_index):
    """Return the first usable (not cooling-off) entry index, or None."""
    now = time.monotonic()
    with self._lock:
      for offset in range(len(self._entries)):
        idx = (start_index + offset) % len(self._entries)
        candidate = self._entries[idx]
        if candidate.cool_off_until <= now:
          return idx
    return None

  def _cool_off(self, index):
    with self._lock:
      self._entries[index].cool_off_until = time.monotonic() + self._cool_off_s

  def _chat_once(self, index, prompt, system, temperature, max_tokens, json_mode):
    entry = self._entries[index]
    entry.rate_limiter.acquire()
    with self._concurrency:
      return entry.transport.chat(
          prompt,
          system=system,
          temperature=(self._profile.temperature
                       if temperature is None else temperature),
          max_tokens=(self._profile.max_tokens if max_tokens is None else max_tokens),
          json_mode=json_mode,
      )

  def _chat_with_rotation(self, prompt, system, temperature, max_tokens, json_mode):
    last_error = None
    for start in range(len(self._entries)):
      index = self._pick_entry(start)
      if index is None:
        continue
      try:
        return self._chat_with_retries(index, prompt, system, temperature, max_tokens,
                                       json_mode)
      except TransportError as exc:
        last_error = exc
        self._cool_off(index)
    raise GatewayError(
        f"All model stack entries failed for profile {self._profile.name!r}: {last_error}"
    )

  def _chat_with_retries(self, index, prompt, system, temperature, max_tokens,
                         json_mode):

    @retry(
        retry=retry_if_exception(_is_transport_error),
        wait=wait_exponential(multiplier=self._retry_min_wait_s,
                              min=self._retry_min_wait_s,
                              max=self._retry_max_wait_s),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    def _call():
      return self._chat_once(index, prompt, system, temperature, max_tokens, json_mode)

    return _call()

  # --------------------------------------------------------------- API -----
  def chat(self, prompt, system=None, temperature=None, max_tokens=None):
    return self._chat_with_rotation(prompt,
                                    system,
                                    temperature,
                                    max_tokens,
                                    json_mode=False)

  def chat_json(self,
                prompt,
                system=None,
                validate=None,
                schema_hint=None,
                temperature=None,
                max_tokens=None):
    """Structured-output call: strict JSON, ≤3 corrective retries.

    Prompts request raw JSON (no code fences) because weak local models
    produce scaffolded output; unparseable responses are treated as
    retryable errors with corrective feedback, never crashes.
    """
    instruction = ("Return STRICT raw JSON only. No markdown, no code fences, no"
                   " commentary.")
    if schema_hint:
      instruction += f" JSON shape: {schema_hint}"
    full_prompt = f"{instruction}\n\n{prompt}"
    corrective = ""
    last_error = None
    for _attempt in range(JSON_RETRY_LIMIT):
      body = full_prompt if not corrective else (
          f"{full_prompt}\n\nYour previous reply was not valid JSON for this schema"
          f" ({last_error}). Return corrected STRICT raw JSON only.")
      # Transport/rotation failures (GatewayError) propagate as-is: the
      # retry loop below only owns JSON-quality problems.
      text = self._chat_with_rotation(body,
                                      system,
                                      temperature,
                                      max_tokens,
                                      json_mode=True)
      parsed = _extract_json(text)
      if parsed is not None:
        if validate is not None:
          problem = validate(parsed)
          if problem is None:
            return parsed
          last_error = problem
          corrective = problem
          continue
        return parsed
      last_error = "unparseable JSON"
      corrective = f"your previous reply was not parseable JSON ({last_error})"
    raise GatewayError(
        f"Structured output failed after {JSON_RETRY_LIMIT} attempts for profile {self._profile.name!r}: {last_error}"
    )

  def chat_with_tools(self,
                      messages,
                      tools,
                      execute,
                      temperature=None,
                      max_tokens=None,
                      max_rounds=4):
    """Bounded tool-calling loop over the model stack.

    `messages` start as OpenAI-format chat history; `tools` are OpenAI
    tool specs; `execute(name, arguments_dict)` runs one tool call and
    must return a JSON-serializable value. Per round: one stack entry
    is picked (rate limit + concurrency + cool-off rotation, mirroring
    `embed`); a text-only answer ends the loop; tool calls are
    executed and their results appended as `role=tool` messages.
    Malformed argument JSON and executor exceptions are fed back to
    the model as corrective tool messages — never crashes. After
    `max_rounds` model turns the loop degrades: `content` is None.
    Raises `GatewayError` only when every stack entry fails (callers
    degrade like any other LLM stage) or when `messages` is not a
    list of OpenAI-format dicts — validated here, before the loop
    consumes rate-limiter budget.
    """
    if not isinstance(messages, list) or not all(
        isinstance(message, dict) for message in messages):
      raise GatewayError("chat_with_tools: 'messages' must be a list of OpenAI-format "
                         "dicts; got "
                         f"{type(messages).__name__}")
    invocations = []
    rounds_used = 0
    for _round in range(max_rounds):
      answer = None
      last_error = None
      for start in range(len(self._entries)):
        index = self._pick_entry(start)
        if index is None:
          continue
        entry = self._entries[index]
        try:
          entry.rate_limiter.acquire()
          with self._concurrency:
            answer = entry.transport.chat_with_tools(
                messages,
                tools,
                temperature=(self._profile.temperature
                             if temperature is None else temperature),
                max_tokens=(self._profile.max_tokens
                            if max_tokens is None else max_tokens),
            )
          break
        except TransportError as exc:
          last_error = exc
          self._cool_off(index)
      if answer is None:
        raise GatewayError(
            f"All model stack entries failed for profile {self._profile.name!r}: {last_error}"
        )
      rounds_used += 1
      calls = answer["tool_calls"]
      if not calls:
        return {
            "content": answer["content"],
            "rounds_used": rounds_used,
            "tool_invocations": invocations,
        }
      messages = messages + [{
          "role":
              "assistant",
          "content":
              answer["content"],
          "tool_calls": [{
              "id": call["id"],
              "type": "function",
              "function": {
                  "name": call["name"],
                  "arguments": call["arguments"]
              },
          } for call in calls],
      }]
      for call in calls:
        invocations.append({
            "id": call["id"],
            "name": call["name"],
            "arguments": call["arguments"],
        })
        try:
          arguments = json.loads(call["arguments"] or "{}")
        except ValueError as exc:
          feedback = f"Invalid JSON arguments ({exc}). Re-issue the call with valid JSON."
        else:
          try:
            feedback = json.dumps(execute(call["name"], arguments))
          except Exception as exc:
            feedback = f"error: {exc!r}"
        messages = messages + [{
            "role": "tool",
            "tool_call_id": call["id"],
            "content": feedback,
        }]
    return {
        "content": None,
        "rounds_used": rounds_used,
        "tool_invocations": invocations,
    }

  def embed(self, text):
    """Embed via the first usable stack entry (rotation + cool-off)."""
    last_error = None
    for start in range(len(self._entries)):
      index = self._pick_entry(start)
      if index is None:
        continue
      entry = self._entries[index]
      try:
        entry.rate_limiter.acquire()
        with self._concurrency:
          return entry.transport.embed(text)
      except TransportError as exc:
        last_error = exc
        self._cool_off(index)
    raise GatewayError(
        f"All model stack entries failed for profile {self._profile.name!r}: {last_error}"
    )

  @property
  def profile(self):
    return self._profile


def _extract_json(text):
  """Parse raw JSON, tolerating a single fenced code block."""
  stripped = text.strip()
  if stripped.startswith("```"):
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
      lines = lines[1:]
    while lines and lines[-1].strip().startswith("```"):
      lines = lines[:-1]
    stripped = "\n".join(lines).strip()
  try:
    return json.loads(stripped)
  except ValueError:
    return None
