"""Gateway tool-loop tests (Phase 6.1): bounded rounds, mid-loop rotation,
argument-JSON corrective feedback, executor-failure feedback, degradation."""

import pytest

from ai_librarian.config.loader import load_config
from ai_librarian.llm.gateway import GatewayError, LLMGateway
from ai_librarian.llm.transport import FakeLLM, TransportError

__all__ = []


def _loop_tool(name="lookup_indexed_symbol", description="Read-only symbol lookup."):
  """Minimal OpenAI tool spec, mirroring what the indexer will register."""
  return {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": {
                  "name": {
                      "type": "string"
                  },
              },
              "required": ["name"],
          },
      },
  }


def _call(call_id, name, arguments):
  return {"id": call_id, "name": name, "arguments": arguments}


def _gateway(profile_name, transports, **kwargs):
  """Same shape as the chat_json helper, but with deterministic timing:
  cool_off_s=0 (failed entries are re-promoted immediately, no sleeps)
  and near-zero retry waits."""
  # The profile's `model` field is the comma-joined model stack,
  # aligned 1:1 with the scripted doubles (same convention as the
  # chat_json tests).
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
  return LLMGateway(profile,
                    transports=transports,
                    cool_off_s=0.0,
                    retry_min_wait_s=0.01,
                    retry_max_wait_s=0.01,
                    **kwargs)


def _record_executor(calls):

  def execute(name, arguments):
    calls.append((name, arguments))
    return {"ok": True, "served": name}

  return execute


_MESSAGES = [{"role": "user", "content": "look up load_parquet"}]


def test_chat_with_tools_single_round_then_answer():
  fake = FakeLLM(model="m1")
  fake.queue("m1", {
      "tool_calls": [_call("id1", "lookup_indexed_symbol", '{"name": "load_parquet"}')]
  })
  fake.queue("m1", "summary text")
  executed = []
  gateway = _gateway("indexer_llm", [fake])
  result = gateway.chat_with_tools(list(_MESSAGES),
                                   tools=[_loop_tool()],
                                   execute=_record_executor(executed))
  assert result["content"] == "summary text"
  assert result["rounds_used"] == 2
  assert result["tool_invocations"] == [
      _call("id1", "lookup_indexed_symbol", '{"name": "load_parquet"}')
  ]
  assert executed == [("lookup_indexed_symbol", {"name": "load_parquet"})]


def test_chat_with_tools_rejects_non_list_messages_before_budget():
  """A str/None 'messages' fails fast as GatewayError (R-09).

  The fake transport must stay empty and the executor untouched: the
  validation happens before the loop can consume rate-limiter budget
  or reach any stack entry.
  """
  fake = FakeLLM(model="m1")
  gateway = _gateway("indexer_llm", [fake])
  for bad_messages in ("look up load_parquet", None, {"role": "user"}):
    with pytest.raises(GatewayError, match="must be a list of OpenAI-format"):
      gateway.chat_with_tools(bad_messages,
                              tools=[_loop_tool()],
                              execute=_record_executor([]))
  assert fake.invocations == []


def test_chat_with_tools_zero_rounds():
  fake = FakeLLM(model="m1")
  fake.queue("m1", "immediate answer")
  executed = []
  gateway = _gateway("indexer_llm", [fake])
  result = gateway.chat_with_tools(list(_MESSAGES),
                                   tools=[_loop_tool()],
                                   execute=_record_executor(executed))
  assert result["content"] == "immediate answer"
  assert result["rounds_used"] == 1
  assert result["tool_invocations"] == []
  assert executed == []


def test_chat_with_tools_max_rounds_exhaustion_degrades():
  fake = FakeLLM(model="m1")
  for i in range(5):
    fake.queue(
        "m1",
        {"tool_calls": [_call(f"id{i}", "lookup_indexed_symbol", '{"name": "x"}')]})
  executed = []
  gateway = _gateway("indexer_llm", [fake])
  result = gateway.chat_with_tools(list(_MESSAGES),
                                   tools=[_loop_tool()],
                                   execute=_record_executor(executed),
                                   max_rounds=4)
  assert result["content"] is None
  assert result["rounds_used"] == 4
  assert len(result["tool_invocations"]) == 4
  assert len(executed) == 4


def test_chat_with_tools_rotates_on_transport_failure_mid_loop():
  primary = FakeLLM(model="primary")
  backup = FakeLLM(model="backup")
  # Rotation is per round: each round starts at entry 0, so the
  # primary must fail in that round for the backup to serve it.
  primary.queue_error("primary", TransportError("boom"))
  backup.queue("backup",
               {"tool_calls": [_call("id1", "lookup_indexed_symbol", '{"name": "x"}')]})
  # Round 2: primary's queue is empty now (loud error), the backup
  # finishes the loop.
  backup.queue("backup", "final answer")
  executed = []
  gateway = _gateway("indexer_llm", [primary, backup])
  result = gateway.chat_with_tools(list(_MESSAGES),
                                   tools=[_loop_tool()],
                                   execute=_record_executor(executed))
  assert result["content"] == "final answer"
  assert result["rounds_used"] == 2
  assert len(executed) == 1
  # Both stack entries were exercised: the primary failed twice and
  # the backup served both rounds.
  assert len(primary.invocations) == 2
  assert len(backup.invocations) == 2
  # The loop grew the conversation: round 2's message payload differs
  # from round 1's (assistant tool_calls + tool result appended).
  assert backup.invocations[0][1] != backup.invocations[1][1]


def test_chat_with_tools_invalid_json_arguments_get_corrective_feedback():
  fake = FakeLLM(model="m1")
  fake.queue("m1", {"tool_calls": [_call("id1", "lookup_indexed_symbol", "{not json")]})
  fake.queue(
      "m1",
      {"tool_calls": [_call("id2", "lookup_indexed_symbol", '{"name": "fixed"}')]})
  fake.queue("m1", "done")
  executed = []
  gateway = _gateway("indexer_llm", [fake])
  result = gateway.chat_with_tools(list(_MESSAGES),
                                   tools=[_loop_tool()],
                                   execute=_record_executor(executed))
  assert result["content"] == "done"
  # The malformed call was surfaced to the model (round 2 re-issued it),
  # but only the valid invocation reached the executor.
  assert len(result["tool_invocations"]) == 2
  assert executed == [("lookup_indexed_symbol", {"name": "fixed"})]


def test_chat_with_tools_executor_failure_fed_back_as_tool_error():
  fake = FakeLLM(model="m1")
  fake.queue(
      "m1",
      {"tool_calls": [_call("id1", "lookup_indexed_symbol", '{"name": "missing"}')]})
  fake.queue("m1", "gave up on tooling")

  def failing_executor(name, arguments):
    raise KeyError(name)

  gateway = _gateway("indexer_llm", [fake])
  result = gateway.chat_with_tools(list(_MESSAGES),
                                   tools=[_loop_tool()],
                                   execute=failing_executor)
  assert result["content"] == "gave up on tooling"
  assert result["rounds_used"] == 2


def test_chat_with_tools_all_entries_failing_raises_gateway_error():
  primary = FakeLLM(model="primary")
  backup = FakeLLM(model="backup")
  primary.queue_error("primary", TransportError("boom"))
  backup.queue_error("backup", TransportError("blam"))
  gateway = _gateway("indexer_llm", [primary, backup])
  with pytest.raises(GatewayError):
    gateway.chat_with_tools(list(_MESSAGES),
                            tools=[_loop_tool()],
                            execute=lambda name, args: {"ok": True})
  # Cool-off is 0s in this helper: the primary is re-promoted
  # immediately and a later call succeeds once scripted.
  primary.queue("primary", "recovered")
  result = gateway.chat_with_tools(list(_MESSAGES),
                                   tools=[_loop_tool()],
                                   execute=lambda name, args: {"ok": True})
  assert result["content"] == "recovered"


def test_chat_with_tools_profile_max_rounds_and_call_site_priority():
  fake = FakeLLM(model="m1")
  for i in range(5):
    fake.queue(
        "m1",
        {"tool_calls": [_call(f"id{i}", "lookup_indexed_symbol", '{"name": "x"}')]})
  # Profile budget 2: the loop degrades after 2 rounds when the
  # call site stays silent.
  gateway = _gateway("indexer_llm", [fake], max_tool_rounds=2)
  result = gateway.chat_with_tools(list(_MESSAGES),
                                   tools=[_loop_tool()],
                                   execute=_record_executor([]))
  assert result["content"] is None
  assert result["rounds_used"] == 2
  # Explicit call-site argument still beats the profile default.
  gateway = _gateway("indexer_llm", [fake], max_tool_rounds=2)
  result = gateway.chat_with_tools(list(_MESSAGES),
                                   tools=[_loop_tool()],
                                   execute=_record_executor([]),
                                   max_rounds=3)
  assert result["rounds_used"] == 3
