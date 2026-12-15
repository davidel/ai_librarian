"""LLM gateway: rate limiting, stack rotation, JSON enforcement.

Sync implementation: a thread-safe token-bucket rate
limiter per endpoint, a bounded concurrency gate per profile, and a
model stack walked left-to-right with a cool-off on failure and
primary re-promotion after the cool-off expires. Structured-output
calls retry malformed JSON up to 3 times with corrective feedback,
wrapping prompts for raw JSON (no code fences) so weak local models
stay usable.

Data flow for every LLM call:

  1. `chat()` / `chat_json()` / `chat_with_tools()` receives a
     `LlmProfile` (model, base_url, api_key_env, temperature, ...)
     plus the prompt/messages.

  2. Rate limiter (token bucket per endpoint): `acquire()` blocks
     until a slot is available, or returns immediately when RPM is
     unset (throttling is opt-in). This is per-endpoint, not
     per-profile — two profiles hitting the same base_url share one
     bucket.

  3. Concurrency gate (bounded semaphore per profile): caps
     simultaneous in-flight calls so a single profile can't exhaust
     the endpoint.

  4. Transport build: `_build_transport()` selects `OpenAITransport`
     (production, any OpenAI-compatible endpoint) or `AzureOpenAITransport`;
     `FakeLLM` (tests only) is injected via conftest.

  5. Model stack rotation: the profile's stack is walked left-to-right.
     On failure, the current entry gets a cool-off and the next entry
     is tried. After the cool-off expires, the primary is re-promoted
     to the head of the stack.

  6. Structured output (chat_json): up to 3 retries with corrective
     feedback on malformed JSON. Prompts are wrapped for raw JSON
     (no code fences) so weak local models stay usable.

  7. Embed (`embed()`): same rate limiter + transport path, but no
     model-stack rotation (embedding uses a single configured model).

Every LLM stage degrades gracefully: failures are logged as warnings,
never raised. This is why search must return results even when the
query LLM is down, and why indexing persists structural records even
when summarization fails (deferred symbols exit 2, not 1).
"""

import json
import threading
import time

from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from ai_librarian.config.defaults import (
    LLM_JSON_RETRY_ROUNDS,
    LLM_MAX_TOOL_ROUNDS,
)
from ai_librarian.llm.transport import (
    AzureOpenAITransport,
    OpenAITransport,
    TransportError,
)

__all__ = [
    "GatewayError",
    "LLMGateway",
    "RateLimiter",
]

COOL_OFF_S = 60.0
RETRY_MIN_WAIT_S = 1.0
RETRY_MAX_WAIT_S = 10.0


class GatewayError(RuntimeError):
  """All stack entries failed (transport or schema), after retries."""


class RateLimiter:
  """Thread-safe minimum-interval limiter (`requests_per_minute`).

  `requests_per_minute=None` (or <= 0) means unlimited: `acquire()`
  never sleeps. Otherwise each call is assigned the next 60/rpm slot
  reservation, so the average rate is honored even with bursts, and
  the sleep happens under the lock — waiters cannot wake simultaneously
  and hammer the endpoint together.
  """

  def __init__(self, requests_per_minute):
    self._min_interval = (0.0 if not requests_per_minute or requests_per_minute <= 0
                          else 60.0 / float(requests_per_minute))
    self._lock = threading.Lock()
    self._next_slot = 0.0

  def acquire(self):
    if self._min_interval <= 0.0:
      return
    with self._lock:
      while True:
        now = time.monotonic()
        wait_for = self._next_slot - now
        if wait_for <= 0.0:
          self._next_slot = max(now, self._next_slot) + self._min_interval
          return
        time.sleep(wait_for)


def _is_transport_error(exc):
  return isinstance(exc, TransportError)


def _build_transport(entry, dimensions=None):
  """Build the production transport for one resolved stack entry.

  The entry's `client` flavor selects the transport class; everything
  else (base_url/model/key/timeout/rpm) is entry data. `dimensions` is
  the embeddings request width and only applies to the embedding lane.
  """
  kwargs = {
      "base_url": entry.base_url,
      "model": entry.model,
      "api_key": entry.api_key,
      "timeout_s": entry.timeout_s,
      "requests_per_minute": entry.requests_per_minute,
  }
  if entry.client == "azure":
    return AzureOpenAITransport(api_version=entry.api_version,
                                dimensions=dimensions,
                                **kwargs)
  return OpenAITransport(dimensions=dimensions, **kwargs)


def _resolve_rpm(entry, profile):
  """Effective rate limit for one entry: entry-level, then profile.

  Both default to None — throttling is opt-in; None means unlimited.
  """
  if entry.requests_per_minute is not None:
    return entry.requests_per_minute
  return profile.requests_per_minute


class _StackEntry:
  """Runtime state for one resolved model stack entry."""

  def __init__(self, profile, entry, transport):
    self.entry = entry
    self.transport = transport
    self.rate_limiter = RateLimiter(_resolve_rpm(entry, profile))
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
               embed_transports=None,
               cool_off_s=None,
               retry_min_wait_s=None,
               retry_max_wait_s=None,
               json_retry_rounds=None,
               max_tool_rounds=None):
    self._profile = profile
    self._cool_off_s = COOL_OFF_S if cool_off_s is None else cool_off_s
    self._json_retry_rounds = (LLM_JSON_RETRY_ROUNDS
                               if json_retry_rounds is None else json_retry_rounds)
    self._max_tool_rounds = (LLM_MAX_TOOL_ROUNDS
                             if max_tool_rounds is None else max_tool_rounds)
    self._retry_min_wait_s = (RETRY_MIN_WAIT_S
                              if retry_min_wait_s is None else retry_min_wait_s)
    self._retry_max_wait_s = (RETRY_MAX_WAIT_S
                              if retry_max_wait_s is None else retry_max_wait_s)
    self._lock = threading.Lock()
    self._concurrency = threading.Semaphore(max(1, profile.max_concurrency))
    if transports is None:
      transports = [_build_transport(entry) for entry in profile.stack]
    if len(transports) != len(profile.stack):
      raise GatewayError(
          f"Transports ({len(transports)}) must match stack entries ({len(profile.stack)})"
      )
    self._entries = [
        _StackEntry(profile, entry, transport)
        for entry, transport in zip(profile.stack, transports, strict=False)
    ]
    lane_entries = list(profile.embedding_stack or [])
    if embed_transports is not None and not lane_entries:
      raise GatewayError(
          "embed_transports provided but the profile has no embedding lane")
    self._embed_entries = None
    if lane_entries:
      if embed_transports is None:
        embed_transports = [
            # Store width is a single profile-level constant, so
            # Matryoshka-style truncation rides on the lane, not
            # per entry.
            _build_transport(entry, dimensions=profile.embedding.get("dimensions"))
            for entry in lane_entries
        ]
      if len(embed_transports) != len(lane_entries):
        raise GatewayError(
            f"Embed transports ({len(embed_transports)}) must match embedding"
            f" stack entries ({len(lane_entries)})")
      # Lane entries carry their own rpm/timeout/base_url/key, so the
      # shared _StackEntry state (limiter + cool-off) works as-is.
      self._embed_entries = [
          _StackEntry(profile, entry, transport)
          for entry, transport in zip(lane_entries, embed_transports, strict=False)
      ]

  def _pick_entry(self, start_index):
    """Return the first usable (not cooling-off) entry index, or None."""
    return self._pick_from(self._entries, start_index)

  def _pick_from(self, entries, start_index):
    """Return the first usable (not cooling-off) entry index, or None."""
    now = time.monotonic()
    with self._lock:
      for offset in range(len(entries)):
        idx = (start_index + offset) % len(entries)
        candidate = entries[idx]
        if candidate.cool_off_until <= now:
          return idx
    return None

  def _cool_off(self, index):
    self._cool_off_entry(self._entries[index])

  def _cool_off_entry(self, entry):
    with self._lock:
      entry.cool_off_until = time.monotonic() + self._cool_off_s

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

  def _embed_once(self, entry, text):
    entry.rate_limiter.acquire()
    with self._concurrency:
      return entry.transport.embed(text)

  def _embed_with_retries(self, entry, text):

    @retry(
        retry=retry_if_exception(_is_transport_error),
        wait=wait_exponential(multiplier=self._retry_min_wait_s,
                              min=self._retry_min_wait_s,
                              max=self._retry_max_wait_s),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    def _call():
      return self._embed_once(entry, text)

    return _call()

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
                temperature=None,
                max_tokens=None,
                max_rounds=None):
    """Structured-output call: strict JSON with bounded corrective retries.

    Prompts request raw JSON (no code fences) because weak local models
    produce scaffolded output; unparseable responses are treated as
    retryable errors with corrective feedback, never crashes. Empty
    replies are different: a reasoning model whose completion budget
    runs out before the payload starts (finish_reason=length,
    content="") cannot be fixed by corrective feedback, so the
    max_tokens cap escalates — doubling each empty round, bounded at
    4x the base cap — until headroom suffices or rounds run out.
    """
    instruction = ("Return STRICT raw JSON only. No markdown, no code fences, no"
                   " commentary.")
    full_prompt = f"{instruction}\n\n{prompt}"
    base_cap = (max_tokens if max_tokens is not None else self._profile.max_tokens)
    cap = base_cap
    cap_ceiling = (4 * base_cap if base_cap is not None else None)
    corrective = ""
    last_error = None
    rounds = (self._json_retry_rounds if max_rounds is None else max_rounds)
    for _attempt in range(rounds):
      body = full_prompt if not corrective else (
          f"{full_prompt}\n\nYour previous reply was not valid JSON for this schema"
          f" ({last_error}). Return corrected STRICT raw JSON only.")
      # Transport/rotation failures (GatewayError) propagate as-is: the
      # retry loop below only owns JSON-quality problems.
      text = self._chat_with_rotation(body, system, temperature, cap, json_mode=True)
      if not text.strip():
        # Truncation signature (empty content at finish_reason=length):
        # more tokens are the only corrective action that can help.
        last_error = ("empty reply (completion budget exhausted at"
                      f" max_tokens={cap})")
        corrective = ("your previous reply was empty; the completion budget"
                      " was too small to finish the JSON")
        if cap is not None:
          cap = min(2 * cap, cap_ceiling)
        continue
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
        f"Structured output failed after {rounds} attempts for profile {self._profile.name!r}: {last_error}"
    )

  def chat_with_tools(self,
                      messages,
                      tools,
                      execute,
                      temperature=None,
                      max_tokens=None,
                      max_rounds=None):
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
    rounds = (self._max_tool_rounds if max_rounds is None else max_rounds)
    for _round in range(rounds):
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
        feedback = self._run_tool_call(call, execute, invocations)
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

  def _run_tool_call(self, call, execute, invocations):
    """Record one tool call and return its feedback string.

    Appends the invocation record to ``invocations`` and runs the
    call: malformed argument JSON and executor exceptions become
    corrective feedback strings, never raises.
    """
    invocations.append({
        "id": call["id"],
        "name": call["name"],
        "arguments": call["arguments"],
    })
    try:
      arguments = json.loads(call["arguments"] or "{}")
    except ValueError as exc:
      return f"Invalid JSON arguments ({exc}). Re-issue the call with valid JSON."
    try:
      return json.dumps(execute(call["name"], arguments))
    except Exception as exc:
      return f"error: {exc!r}"

  def embed(self, text):
    """Embed via the explicit embedding lane when configured.

    With no `embedding:` block the lane is the chat stack itself
    (legacy shared-model behavior). With a lane, `embedding_stack`
    entries carry their own model/base_url/key/rpm, and transport
    failures cool that lane entry off and rotate within the lane —
    the chat stack is untouched by embed failures.
    """
    entries = self._embed_entries or self._entries
    label = ("embedding lane" if self._embed_entries is not None else "model stack")
    last_error = None
    for start in range(len(entries)):
      index = self._pick_from(entries, start)
      if index is None:
        continue
      entry = entries[index]
      try:
        return self._embed_with_retries(entry, text)
      except TransportError as exc:
        last_error = exc
        self._cool_off_entry(entry)
    raise GatewayError(
        f"All {label} entries failed for profile {self._profile.name!r}: {last_error}")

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
