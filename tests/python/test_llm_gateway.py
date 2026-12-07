"""Gateway tests: rate limiting, stack rotation, JSON enforcement."""

import pytest

from ai_librarian.config.loader import load_config
from ai_librarian.llm.gateway import GatewayError, LLMGateway
from ai_librarian.llm.transport import FakeLLM, TransportError

__all__ = []


def _gateway(profile_name, transports, **kwargs):
  # The profile stack mirrors the transports' own model names, so
  # entries align 1:1 with the scripted doubles.
  config = load_config(environ={},
                       overrides={
                           "llm": {
                               profile_name: {
                                   "model": ",".join(t.model for t in transports)
                               },
                               "query_llm": {
                                   "model": ",".join(t.model for t in transports)
                               },
                           },
                       })
  profile = config.llm_profile(profile_name)
  # Defaults tuned for tests: instant transport retries, zero cool-off.
  kwargs.setdefault("cool_off_s", 0.0)
  kwargs.setdefault("retry_min_wait_s", 0.01)
  kwargs.setdefault("retry_max_wait_s", 0.01)
  return LLMGateway(profile, transports=transports, **kwargs)


def test_transport_error_rotates_to_next_entry():
  primary = FakeLLM(model="llama3.1:8b")
  fallback = FakeLLM(model="fake-fallback")
  primary.queue_error("llama3.1:8b", TransportError("429 too many"))
  fallback.queue("fake-fallback", '{"answer": 42}')
  gateway = _gateway("indexer_llm", [primary, fallback])
  result = gateway.chat_json("say the answer")
  assert result == {"answer": 42}
  # Transport errors retry (3 attempts, exponential backoff) before
  # rotating: the primary saw the full retry budget, then the fallback
  # served the call.
  assert len(primary.invocations) == 3
  assert len(fallback.invocations) == 1


def test_all_entries_failing_raises_gateway_error():
  first = FakeLLM(model="llama3.1:8b")
  second = FakeLLM(model="fake-fallback")
  first.queue_error("llama3.1:8b", TransportError("500"))
  second.queue_error("fake-fallback", TransportError("503"))
  gateway = _gateway("indexer_llm", [first, second])
  with pytest.raises(GatewayError):
    gateway.chat("hi")
  # Both entries exhausted their retry budget before the gateway gave up.
  assert len(first.invocations) == 3
  assert len(second.invocations) == 3


def test_cool_off_expires_and_primary_is_repromoted():
  primary = FakeLLM(model="llama3.1:8b")
  primary.queue_error("llama3.1:8b", TransportError("boom"))
  gateway = _gateway("indexer_llm", [primary])
  with pytest.raises(GatewayError):
    gateway.chat("once")
  # Cool-off expired instantly (gateway built with cool_off_s=0.0): the
  # primary is re-promoted on the next call and the scripted queue
  # serves the recovery response (3 retry invocations + 1 success).
  primary.queue("llama3.1:8b", "recovered")
  assert gateway.chat("twice") == "recovered"
  assert len(primary.invocations) == 4
  # The re-promoted primary keeps serving subsequent calls.
  primary.queue("llama3.1:8b", "again")
  assert gateway.chat("third") == "again"
  assert len(primary.invocations) == 5


def test_chat_json_retries_malformed_then_succeeds():
  llm = FakeLLM(model="llama3.1:8b")
  llm.queue("llama3.1:8b", "```json\n{\"broken\":\n```")
  llm.queue("llama3.1:8b", '{"ok": true}')
  gateway = _gateway("indexer_llm", [llm])
  result = gateway.chat_json("give me json")
  assert result == {"ok": True}
  assert len(llm.invocations) == 2


def test_chat_json_gives_up_after_limit():
  llm = FakeLLM(model="llama3.1:8b")
  for _ in range(3):
    llm.queue("llama3.1:8b", "not json at all")
  gateway = _gateway("indexer_llm", [llm])
  with pytest.raises(GatewayError):
    gateway.chat_json("give me json")
  assert len(llm.invocations) == 3


def test_chat_json_validator_feedback():
  llm = FakeLLM(model="llama3.1:8b")
  llm.queue("llama3.1:8b", '{"kind": "wrong"}')
  llm.queue("llama3.1:8b", '{"kind": "pip"}')

  def validate(raw):
    if raw.get("kind") not in ("pip", "apt"):
      return "kind must be pip or apt"
    return None

  gateway = _gateway("indexer_llm", [llm])
  result = gateway.chat_json("install spec", validate=validate)
  assert result == {"kind": "pip"}
  assert len(llm.invocations) == 2


def test_chat_json_parse_failure_uses_corrective_prompt():
  """R-03: unparseable replies must attach feedback, not repeat verbatim."""
  llm = FakeLLM(model="llama3.1:8b")
  llm.queue("llama3.1:8b", "Here is your JSON: {bad")
  llm.queue("llama3.1:8b", '{"ok": true}')
  gateway = _gateway("indexer_llm", [llm])
  result = gateway.chat_json("give me json")
  assert result == {"ok": True}
  assert len(llm.invocations) == 2
  first_prompt_hash = llm.invocations[0][1]
  second_prompt_hash = llm.invocations[1][1]
  assert first_prompt_hash != second_prompt_hash, (
      "the corrective retry prompt must differ from the original prompt")


def test_rate_limiter_spacing():
  import time

  from ai_librarian.llm.gateway import RateLimiter
  limiter = RateLimiter(requests_per_minute=6000.0)  # 10ms spacing
  started = time.monotonic()
  for _ in range(3):
    limiter.acquire()
  elapsed = time.monotonic() - started
  assert elapsed >= 0.02  # at least 2 * 10ms
  unlimited = RateLimiter(requests_per_minute=0)
  assert unlimited._min_interval == 0.0
  by_none = RateLimiter(requests_per_minute=None)
  assert by_none._min_interval == 0.0
  started = time.monotonic()
  for _ in range(5):
    by_none.acquire()
  assert time.monotonic() - started < 0.5


def test_rate_limiter_none_never_sleeps(monkeypatch):
  import time as time_mod

  from ai_librarian.llm import gateway

  def _explode(_seconds):
    raise AssertionError("Unlimited limiter must not sleep")

  monkeypatch.setattr(time_mod, "sleep", _explode)
  limiter = gateway.RateLimiter(requests_per_minute=None)
  for _ in range(5):
    limiter.acquire()


def test_rate_limiter_real_sleep_pacing():
  """A small RPM must pace via real sleeps (no clock monkeypatching).

  Covers the production sleep path end-to-end: three acquires at 240
  rpm incur two 250ms spacing sleeps. The floor proves pacing happened;
  the ceiling guards against runaway spacing slowing the suite down.
  """
  import time

  from ai_librarian.llm.gateway import RateLimiter
  limiter = RateLimiter(requests_per_minute=240.0)  # 250ms spacing
  started = time.monotonic()
  for _ in range(3):
    limiter.acquire()
  elapsed = time.monotonic() - started
  assert elapsed >= 0.5  # two 250ms sleeps must have actually happened
  assert elapsed < 1.5  # runaway spacing would blow the test budget


def test_fake_llm_deterministic_embeddings():
  a = FakeLLM().embed("mahalanobis distance")
  b = FakeLLM().embed("mahalanobis distance")
  c = FakeLLM().embed("cosine similarity")
  assert a == b
  assert a != c
  assert len(a) == FakeLLM.FAKE_DIM


def test_chat_json_round_budget_comes_from_profile():
  llm = FakeLLM(model="llama3.1:8b")
  for _ in range(3):
    llm.queue("llama3.1:8b", "not json at all")
  gateway = _gateway("indexer_llm", [llm], json_retry_rounds=2)
  with pytest.raises(GatewayError):
    gateway.chat_json("give me json")
  assert len(llm.invocations) == 2
  # The call-site override still wins over the profile value: with
  # max_rounds=1 there is exactly one attempt, so the very first
  # payload must be the valid one.
  llm = FakeLLM(model="llama3.1:8b")
  llm.queue("llama3.1:8b", '{"answer": 42}')
  gateway = _gateway("indexer_llm", [llm], json_retry_rounds=2)
  result = gateway.chat_json("give me json", max_rounds=1)
  assert result == {"answer": 42}
  assert len(llm.invocations) == 1


def test_chat_json_error_message_reports_rounds_used():
  llm = FakeLLM("llama3.1:8b")
  for _ in range(2):
    llm.queue("llama3.1:8b", "still not json")
  gateway = _gateway("indexer_llm", [llm], json_retry_rounds=2)
  with pytest.raises(GatewayError, match=r"after 2 attempts"):
    gateway.chat_json("give me json")


def _profile_max_tokens(profile_name, max_tokens, **extra):
  spec = {"model": "llama3.1:8b", "max_tokens": max_tokens}
  spec.update(extra)
  config = load_config(environ={}, overrides={"llm": {profile_name: spec}})
  return config.llm_profile(profile_name)


def test_chat_json_empty_reply_escalates_max_tokens():
  # The e2e2 failure mode: a reasoning model burns the whole cap on
  # chain-of-thought, so content comes back EMPTY (finish_reason=
  # length). Corrective feedback cannot fix an empty reply — the
  # gateway must raise the cap instead of re-asking at the same one.
  llm = FakeLLM("llama3.1:8b")
  llm.queue("llama3.1:8b", "")  # round 1: budget exhausted
  llm.queue("llama3.1:8b", '{"answer": 42}')
  profile = _profile_max_tokens("indexer_llm", 1600)
  gateway = LLMGateway(profile, transports=[llm], cool_off_s=0.0)
  assert gateway.chat_json("give me json") == {"answer": 42}
  # Round 2 got a doubled cap: 1600 -> 3200.
  assert llm.invocations == [("llama3.1:8b", llm.invocations[0][1], 1600),
                             ("llama3.1:8b", llm.invocations[1][1], 3200)]


def test_chat_json_escalation_is_bounded_at_four_times_base():
  llm = FakeLLM("llama3.1:8b")
  llm.queue("llama3.1:8b", "")
  llm.queue("llama3.1:8b", "")
  llm.queue("llama3.1:8b", '{"answer": 42}')
  # 1600 -> 3200 -> 6400: the ceiling is 4x base, so the second
  # doubling is clamped (6400, not 12_800). The extra json_retry_rounds
  # budget proves the clamp — not round scarcity — ends the growth.
  profile = _profile_max_tokens("indexer_llm", 1600, json_retry_rounds=4)
  gateway = LLMGateway(profile, transports=[llm], cool_off_s=0.0)
  assert gateway.chat_json("give me json", max_rounds=4) == {"answer": 42}
  caps = [entry[2] for entry in llm.invocations]
  assert caps == [1600, 3200, 6400]


def test_chat_json_empty_reply_without_cap_escalates_prompt_only():
  llm = FakeLLM("llama3.1:8b")
  llm.queue("llama3.1:8b", "")
  llm.queue("llama3.1:8b", '{"answer": 42}')
  profile = _profile_max_tokens("indexer_llm", None)
  gateway = LLMGateway(profile, transports=[llm], cool_off_s=0.0)
  gateway.chat_json("give me json")
  # No cap configured -> nothing to escalate, the corrective note
  # still rides along.
  assert all(entry[2] is None for entry in llm.invocations)


def test_chat_json_schema_violation_keeps_base_cap():
  # A wrong-schema (but parseable) reply is not a budget problem:
  # "answer smaller" feedback at the SAME cap is the right corrective
  # action; escalating would waste the caller's token budget.
  llm = FakeLLM("llama3.1:8b")
  llm.queue("llama3.1:8b", '{"wrong": "shape"}')
  llm.queue("llama3.1:8b", '{"answer": 42}')
  llm.queue("llama3.1:8b", '{"answer": 42}')
  profile = _profile_max_tokens("indexer_llm", 1600)
  gateway = LLMGateway(profile, transports=[llm], cool_off_s=0.0)
  assert gateway.chat_json("give me json",
                           validate=lambda parsed: None
                           if "answer" in parsed else "missing answer") == {
                               "answer": 42
                           }
  caps = [entry[2] for entry in llm.invocations]
  assert caps == [1600, 1600]


def test_chat_json_empty_reply_error_reports_budget():
  llm = FakeLLM("llama3.1:8b")
  # 3 empty rounds at the default budget: the final error reports the
  # cap of the LAST attempt (1600 -> 3200 -> 6400), so an operator
  # sees exactly how far escalation already reached.
  for _ in range(3):
    llm.queue("llama3.1:8b", "")
  profile = _profile_max_tokens("indexer_llm", 1600)
  gateway = LLMGateway(profile, transports=[llm], cool_off_s=0.0)
  with pytest.raises(GatewayError, match=r"empty reply.*max_tokens=6400"):
    gateway.chat_json("give me json")
