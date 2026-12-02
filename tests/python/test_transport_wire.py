"""Regression: the production transport must implement the wire surface.

The F1 commit dropped OpenAITransport.chat/embed while leaving the
abstract base raising NotImplementedError; the offline FakeLLM double
kept every gateway test green, and the gap only surfaced in the live
e2e2 rig (every chat call exploded). These tests run
OpenAITransport against a stubbed SDK client (the same client seam
production code uses), so the wire call shapes are locked in.
"""

from unittest import mock

import pytest

from ai_librarian.llm import transport as transport_mod
from ai_librarian.llm.transport import LLMTransport, OpenAITransport, TransportError


class _SdkError(Exception):
  pass


def _client(**chat_reply):
  """A stub of the sync openai.OpenAI client seam."""
  client = mock.MagicMock()
  if chat_reply:
    client.chat.completions.create.return_value = chat_reply["content"]
  return client


def _message(content="ok", tool_calls=None):
  message = mock.MagicMock()
  message.content = content
  message.tool_calls = tool_calls or []
  return message


def _tool_call(call_id, name, arguments):
  call = mock.MagicMock()
  call.id = call_id
  call.function.name = name
  call.function.arguments = arguments
  return call


def _completion(message):
  response = mock.MagicMock()
  response.choices = [mock.MagicMock(message=message)]
  return response


def _embedding_client(dimension=3):
  client = mock.MagicMock()
  response = mock.MagicMock()
  response.data = [mock.MagicMock(embedding=[0.5, -0.25, 1.0])]
  client.embeddings.create.return_value = response
  return client


def _transport(client):
  obj = OpenAITransport.__new__(OpenAITransport)
  obj._base_url = "http://x"
  obj._model = "test-model"
  obj._api_key = None
  obj._timeout_s = 5
  obj._dimensions = None
  obj._client = client
  return obj


def test_chat_sends_wire_shaped_request():
  client = mock.MagicMock()
  client.chat.completions.create.return_value = _completion(_message("hi"))
  result = _transport(client).chat("q", system="s", max_tokens=8)
  client.chat.completions.create.assert_called_once()
  kwargs = client.chat.completions.create.call_args.kwargs
  assert kwargs["model"] == "test-model"
  assert kwargs["messages"] == [
      {
          "role": "system",
          "content": "s"
      },
      {
          "role": "user",
          "content": "q"
      },
  ]
  assert kwargs["max_tokens"] == 8
  assert result == "hi"


def test_chat_json_mode_sets_response_format():
  client = mock.MagicMock()
  client.chat.completions.create.return_value = _completion(_message("{}"))
  _transport(client).chat("q", json_mode=True)
  kwargs = client.chat.completions.create.call_args.kwargs
  assert kwargs["response_format"] == {"type": "json_object"}


def test_chat_wraps_sdk_errors_as_transport_error():
  client = mock.MagicMock()
  client.chat.completions.create.side_effect = _SdkError("boom")
  with pytest.raises(TransportError):
    _transport(client).chat("q")


def test_chat_with_tools_maps_tool_calls():
  client = mock.MagicMock()
  call = _tool_call("t1", "search", "{}")
  client.chat.completions.create.return_value = _completion(
      _message(content=None, tool_calls=[call]))
  result = _transport(client).chat_with_tools([{
      "role": "user",
      "content": "q"
  }],
                                              tools=[])
  client.chat.completions.create.assert_called_once()
  kwargs = client.chat.completions.create.call_args.kwargs
  assert kwargs["tools"] == []
  assert result["content"] is None
  assert result["tool_calls"] == [{"id": "t1", "name": "search", "arguments": "{}"}]


def test_embed_returns_vector_and_width():
  client = _embedding_client()
  vector = _transport(client).embed("hello")
  client.embeddings.create.assert_called_once()
  kwargs = client.embeddings.create.call_args.kwargs
  assert kwargs["model"] == "test-model"
  assert kwargs["input"] == "hello"
  assert "dimensions" not in kwargs
  assert vector == [0.5, -0.25, 1.0]


def test_embed_passes_dimensions_when_configured():
  obj = _transport(_embedding_client())
  obj._dimensions = 768
  obj.embed("hello")
  kwargs = obj._client.embeddings.create.call_args.kwargs
  assert kwargs["dimensions"] == 768


def test_transport_surface_is_abstract():
  base = LLMTransport()
  with pytest.raises(NotImplementedError):
    base.chat("q")
  with pytest.raises(NotImplementedError):
    base.embed("t")


def test_azure_flavor_is_openai_subclass():
  assert issubclass(transport_mod.AzureOpenAITransport, OpenAITransport)
