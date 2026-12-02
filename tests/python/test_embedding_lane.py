"""Embedding-lane (F1) tests: explicit `embedding:` block, gateway routing.

Offline only: the config surface (lane parsing, inheritance, strict
errors, env overrides) and gateway lane routing/rotation/rate-limit
isolation over scripted transport doubles. No `_`-prefixed internals.
"""

import hashlib
import time

import pytest

from ai_librarian.config import DEFAULT_BASE_URL, ConfigError, load_config
from ai_librarian.llm import gateway as gateway_module
from ai_librarian.llm.gateway import GatewayError, LLMGateway
from ai_librarian.llm.transport import (
    AzureOpenAITransport,
    FakeLLM,
    LLMTransport,
    TransportError,
)

__all__ = []


class _LaneFake(LLMTransport):
  """Scripted embed double: serves model-tagged deterministic vectors,
  optionally failing the next N embed calls (the gateway's retry budget
  consumes those). Chat methods are never used in lane tests."""

  def __init__(self, model, base_url="fake://lane"):
    self._model = model
    self._base_url = base_url
    self.embed_calls = 0
    self.fail_next = 0

  @property
  def model(self):
    return self._model

  @property
  def base_url(self):
    return self._base_url

  def embed(self, text):
    self.embed_calls += 1
    if self.fail_next > 0:
      self.fail_next -= 1
      raise TransportError(f"scripted failure from {self._model!r}")
    digest = hashlib.sha256(f"{self._model}:{text}".encode()).digest()
    return [digest[i] / 16.0 for i in range(16)]


class _TransportSpy:
  """Records OpenAITransport construction kwargs; never serves."""

  instances = []

  def __init__(self,
               base_url,
               model,
               api_key=None,
               timeout_s=None,
               requests_per_minute=None,
               dimensions=None,
               api_version=None):
    self.base_url_arg = base_url
    self.model_arg = model
    self.api_key_arg = api_key
    self.timeout_arg = timeout_s
    self.rpm_arg = requests_per_minute
    self.dimensions_arg = dimensions
    self.api_version_arg = api_version
    _TransportSpy.instances.append(self)

  @property
  def model(self):
    return self.model_arg

  @property
  def base_url(self):
    return self.base_url_arg

  def embed(self, text):
    raise TransportError("the spy never serves")


def _profile(overrides, environ=None):
  return load_config(environ=environ or {},
                     overrides=overrides).llm_profile("indexer_llm")


def _gateway(profile, transports, embed_transports=None, cool_off_s=0.0):
  return LLMGateway(profile,
                    transports=transports,
                    embed_transports=embed_transports,
                    cool_off_s=cool_off_s,
                    retry_min_wait_s=0.01,
                    retry_max_wait_s=0.01)


# --------------------------------------------------------- config surface --


def test_lane_defaults_inherit_from_profile():
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "base_url": "http://chat:1/v1",
              "api_key": "chat-key",
              "requests_per_minute": 30,
              "timeout_s": 300,
              "embedding": {
                  "model": "embed-model",
                  "dimension": 2048,
              },
          },
      },
  })
  assert profile.embedding_model == "embed-model"
  assert profile.embedding_dimension == 2048
  entry = profile.embedding_stack[0]
  assert entry.model == "embed-model"
  assert entry.base_url == "http://chat:1/v1"
  assert entry.api_key == "chat-key"
  assert entry.requests_per_minute == 30
  assert entry.timeout_s == 300


def test_lane_explicit_keys_override_profile():
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "base_url": "http://chat:1/v1",
              "requests_per_minute": 30,
              "timeout_s": 300,
              "embedding": {
                  "model": "embed-model",
                  "base_url": "http://embed:2/v1",
                  "api_key": "embed-key",
                  "requests_per_minute": 20,
                  "timeout_s": 60,
                  "dimension": 768,
              },
          },
      },
  })
  entry = profile.embedding_stack[0]
  assert entry.base_url == "http://embed:2/v1"
  assert entry.api_key == "embed-key"
  assert entry.requests_per_minute == 20
  assert entry.timeout_s == 60


def test_lane_without_block_shares_chat_model():
  profile = _profile({"llm": {"indexer_llm": {"model": "chat-model"}}})
  assert profile.embedding_model is None
  assert profile.embedding_stack == []
  assert profile.embedding_dimension == 768


def test_lane_stack_replicas_same_model_two_endpoints():
  profile = _profile({
      "providers": {
          "superproxy": {
              "base_url": "http://super:1/v1",
          },
      },
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "embedding": {
                  "model": "superproxy:embed-replica",
                  "stack": "embed-replica",
              },
          },
      },
  })
  # Registry-owned endpoint for the primary; a bare second endpoint.
  primary, fallback = profile.embedding_stack
  assert primary.model == "embed-replica"
  assert primary.base_url == "http://super:1/v1"
  assert fallback.model == "embed-replica"
  assert fallback.provider is None
  assert fallback.base_url == DEFAULT_BASE_URL

  # The reverse: bare primary, registry-owned fallback endpoint.
  profile = _profile({
      "providers": {
          "superproxy": {
              "base_url": "http://super:1/v1",
          },
      },
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "embedding": {
                  "model": "embed-replica",
                  "stack": "superproxy:embed-replica",
              },
          },
      },
  })
  primary, fallback = profile.embedding_stack
  assert primary.model == "embed-replica"
  assert primary.provider is None
  assert fallback.model == "embed-replica"
  assert fallback.base_url == "http://super:1/v1"
  assert fallback.provider == "superproxy"


def test_lane_stack_rejects_mixed_models():
  with pytest.raises(ConfigError, match="same model"):
    _profile({
        "llm": {
            "indexer_llm": {
                "model": "chat-model",
                "embedding": {
                    "model": "embed-a",
                    "stack": "embed-b",
                },
            },
        },
    })
  # provider prefixes do not fool the guard
  with pytest.raises(ConfigError, match="same model"):
    _profile({
        "llm": {
            "indexer_llm": {
                "model": "chat-model",
                "embedding": {
                    "model": "embed-a",
                    "stack": "superproxy:embed-b",
                },
            },
        },
    })


def test_lane_requires_model_when_block_present():
  with pytest.raises(ConfigError, match="embedding.model is required"):
    _profile({
        "llm": {
            "indexer_llm": {
                "model": "chat-model",
                "embedding": {
                    "dimension": 2048,
                },
            },
        },
    })
  with pytest.raises(ConfigError, match="embedding.model is required"):
    _profile({"llm": {"indexer_llm": {"model": "m", "embedding": {}}}})


def test_lane_unknown_key_rejected():
  with pytest.raises(ConfigError, match="Unknown llm.indexer_llm.embedding"):
    _profile({
        "llm": {
            "indexer_llm": {
                "model": "m",
                "embedding": {
                    "model": "embed-model",
                    "embedder": "typo",
                },
            },
        },
    })


def test_lane_non_table_rejected():
  with pytest.raises(ConfigError, match="embedding must be a table"):
    _profile({"llm": {"indexer_llm": {"model": "m", "embedding": "embed-model"}}})


def test_lane_dimension_must_be_int():
  with pytest.raises(ConfigError, match="embedding.dimension"):
    _profile({
        "llm": {
            "indexer_llm": {
                "model": "m",
                "embedding": {
                    "model": "embed-model",
                    "dimension": "wide",
                },
            },
        },
    })


def test_lane_env_overrides():
  profile = _profile({"llm": {
      "indexer_llm": {
          "model": "chat-model"
      }
  }},
                     environ={
                         "AI_LIBRARIAN_LLM__INDEXER_LLM__EMBEDDING__MODEL": "env-embed",
                         "AI_LIBRARIAN_LLM__INDEXER_LLM__EMBEDDING__DIMENSION": "2048",
                     })
  assert profile.embedding_model == "env-embed"
  assert profile.embedding_dimension == 2048
  assert profile.embedding_stack[0].model == "env-embed"


def test_redacted_dict_masks_lane_keys():
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "api_key": "chat-secret",
              "embedding": {
                  "model": "embed-model",
                  "api_key": "embed-secret",
                  "stack": "embed-model",
              },
          },
      },
  })
  raw = profile.redacted_dict()
  assert raw["api_key"] == "***"
  assert all(entry["api_key"] == "***" for entry in raw["embedding_stack"])
  assert raw["embedding_stack"][0]["api_key"] == "***"


# ------------------------------------------------------------- gateway -----


def test_gateway_embed_uses_lane_transports():
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "embedding": {
                  "model": "embed-a",
              },
          },
      },
  })
  chat = _LaneFake("chat-model")
  lane = _LaneFake("embed-a")
  gateway = _gateway(profile, [chat], embed_transports=[lane])
  vector = gateway.embed("hello")
  assert vector == _LaneFake("embed-a").embed("hello")
  assert lane.embed_calls == 1
  assert chat.embed_calls == 0


def test_gateway_embed_falls_back_to_chat_stack_without_lane():
  profile = _profile({"llm": {"indexer_llm": {"model": "chat-model"}}})
  chat = _LaneFake("chat-model")
  gateway = _gateway(profile, [chat])
  gateway.embed("hello")
  assert chat.embed_calls == 1


def test_gateway_embed_rotates_within_lane():
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-a,chat-b",
              "embedding": {
                  "model": "embed-a",
                  "stack": "embed-a",
              },
          },
      },
  })
  chat_a, chat_b = _LaneFake("chat-a"), _LaneFake("chat-b")
  lane_a, lane_b = _LaneFake("embed-a"), _LaneFake("embed-a")
  # Two distinct double instances for the same slug: replicas on two
  # endpoints, which is exactly what the lane stack means.
  assert lane_a is not lane_b
  lane_a.fail_next = 3  # exhaust the gateway's per-entry retry budget
  gateway = _gateway(profile, [chat_a, chat_b], embed_transports=[lane_a, lane_b])
  vector = gateway.embed("hello")
  assert vector == _LaneFake("embed-a").embed("hello")
  assert lane_a.embed_calls == 3
  assert lane_b.embed_calls == 1
  assert chat_a.embed_calls == 0
  assert chat_b.embed_calls == 0


def test_gateway_embed_lane_all_fail_raises_lane_error():
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "embedding": {
                  "model": "embed-a",
              },
          },
      },
  })
  lane = _LaneFake("embed-a")
  lane.fail_next = 99
  gateway = _gateway(profile, [_LaneFake("chat-model")], embed_transports=[lane])
  with pytest.raises(GatewayError, match="embedding lane"):
    gateway.embed("hello")


def test_gateway_embed_failure_leaves_chat_stack_usable():
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "embedding": {
                  "model": "embed-a",
              },
          },
      },
  })
  chat = FakeLLM(model="chat-model")
  chat.queue("chat-model", "chat answer")
  lane = _LaneFake("embed-a")
  lane.fail_next = 99
  # Long cool-off: if embed failures touched the chat entry, chat would
  # refuse to run until it expires.
  gateway = _gateway(profile, [chat], embed_transports=[lane], cool_off_s=30.0)
  with pytest.raises(GatewayError):
    gateway.embed("hello")
  assert gateway.chat("hi") == "chat answer"
  assert len(chat.invocations) == 1


def test_gateway_embed_lane_rate_limit_is_lane_local():
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "requests_per_minute": 60,  # 1s interval — would block
              "embedding": {
                  "model": "embed-a",
                  "requests_per_minute": 6000,  # 10ms interval
              },
          },
      },
  })
  lane = _LaneFake("embed-a")
  gateway = _gateway(profile, [_LaneFake("chat-model")], embed_transports=[lane])
  started = time.monotonic()
  gateway.embed("one")
  gateway.embed("two")
  elapsed = time.monotonic() - started
  assert elapsed >= 0.009  # lane limiter (10ms) spaced the two calls
  assert elapsed < 0.5  # profile limiter (1s) never engaged


def test_gateway_builds_lane_transports_superproxy_style(monkeypatch):
  _TransportSpy.instances = []
  monkeypatch.setattr(gateway_module, "OpenAITransport", _TransportSpy)
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "base_url": "http://super:1/v1",
              "embedding": {
                  "model": "embed-a",
                  "requests_per_minute": 20,
                  "timeout_s": 45,
              },
          },
      },
  })
  _gateway(profile, [_TransportSpy("http://unused/v1", "chat-model")])
  spy = next(s for s in _TransportSpy.instances if s.model_arg == "embed-a")
  assert spy.base_url_arg == "http://super:1/v1"
  assert spy.api_key_arg is None  # proxy holds the key
  assert spy.timeout_arg == 45


def test_gateway_builds_lane_transports_direct_style(monkeypatch):
  _TransportSpy.instances = []
  monkeypatch.setattr(gateway_module, "OpenAITransport", _TransportSpy)
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "embedding": {
                  "model": "embed-a",
                  "base_url": "https://api.provider.example/v1",
                  "api_key": "sk-secret",
              },
          },
      },
  })
  _gateway(profile, [_TransportSpy("http://unused/v1", "chat-model")])
  spy = next(s for s in _TransportSpy.instances if s.model_arg == "embed-a")
  assert spy.base_url_arg == "https://api.provider.example/v1"
  assert spy.api_key_arg == "sk-secret"


def test_lane_dimensions_set_store_width_and_request_param(monkeypatch):
  _TransportSpy.instances = []
  monkeypatch.setattr(gateway_module, "OpenAITransport", _TransportSpy)
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "embedding": {
                  "model": "embed-a",
                  "dimensions": 1024,  # 2048-dim model truncated to 1024
              },
          },
      },
  })
  # The request parameter is the width the store is created with.
  assert profile.embedding_dimension == 1024
  _gateway(profile, [_TransportSpy("http://unused/v1", "chat-model")])
  spy = next(s for s in _TransportSpy.instances if s.model_arg == "embed-a")
  assert spy.dimensions_arg == 1024


def test_lane_dimension_alone_also_requests_that_width(monkeypatch):
  _TransportSpy.instances = []
  monkeypatch.setattr(gateway_module, "OpenAITransport", _TransportSpy)
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "embedding": {
                  "model": "embed-a",
                  "dimension": 1024,
              },
          },
      },
  })
  assert profile.embedding_dimension == 1024
  _gateway(profile, [_TransportSpy("http://unused/v1", "chat-model")])
  spy = next(s for s in _TransportSpy.instances if s.model_arg == "embed-a")
  assert spy.dimensions_arg == 1024


def test_lane_dimension_and_dimensions_must_agree():
  with pytest.raises(ConfigError, match="must equal"):
    _profile({
        "llm": {
            "indexer_llm": {
                "model": "m",
                "embedding": {
                    "model": "embed-a",
                    "dimension": 768,
                    "dimensions": 1024,
                },
            },
        },
    })


def test_lane_rejects_unknown_client_flavor():
  with pytest.raises(ConfigError, match="client must be"):
    _profile({
        "llm": {
            "indexer_llm": {
                "model": "m",
                "embedding": {
                    "model": "embed-a",
                    "client": "vertex",
                },
            },
        },
    })
  with pytest.raises(ConfigError, match="client must be"):
    _profile({"llm": {"indexer_llm": {"model": "m", "client": "bedrock"}}})


class _AzureTransportSpy(LLMTransport):
  """Captures AzureOpenAITransport construction kwargs; never serves."""

  instances = []

  def __init__(self,
               base_url,
               model,
               api_key=None,
               timeout_s=None,
               requests_per_minute=None,
               api_version=None,
               dimensions=None):
    self.base_url_arg = base_url
    self.model_arg = model
    self.api_key_arg = api_key
    self.api_version_arg = api_version
    self.dimensions_arg = dimensions
    _AzureTransportSpy.instances.append(self)

  @property
  def model(self):
    return self.model_arg

  @property
  def base_url(self):
    return self.base_url_arg

  def embed(self, text):
    raise TransportError("the spy never serves")


def test_gateway_builds_azure_lane_transport(monkeypatch):
  _TransportSpy.instances = []
  _AzureTransportSpy.instances = []
  monkeypatch.setattr(gateway_module, "OpenAITransport", _TransportSpy)
  monkeypatch.setattr(gateway_module, "AzureOpenAITransport", _AzureTransportSpy)
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "chat-model",
              "embedding": {
                  "model": "my-embed-deployment",
                  "client": "azure",
                  "base_url": "https://res.openai.azure.com",
                  "api_version": "2024-02-01",
                  "api_key": "azure-key",
              },
          },
      },
  })
  _gateway(profile, [_TransportSpy("http://unused/v1", "chat-model")])
  spy = _AzureTransportSpy.instances[-1]
  assert spy.model_arg == "my-embed-deployment"
  assert spy.base_url_arg == "https://res.openai.azure.com"
  assert spy.api_version_arg == "2024-02-01"
  assert spy.api_key_arg == "azure-key"


def test_gateway_chat_transport_inherits_profile_flavor(monkeypatch):
  _TransportSpy.instances = []
  _AzureTransportSpy.instances = []
  monkeypatch.setattr(gateway_module, "OpenAITransport", _TransportSpy)
  monkeypatch.setattr(gateway_module, "AzureOpenAITransport", _AzureTransportSpy)
  profile = _profile({
      "llm": {
          "indexer_llm": {
              "model": "deploy-chat",
              "client": "azure",
              "base_url": "https://res.openai.azure.com",
              "api_version": "2024-02-01",
          },
      },
  })
  # No injected transports: the gateway builds them (spies, here).
  LLMGateway(profile, cool_off_s=0.0, retry_min_wait_s=0.01, retry_max_wait_s=0.01)
  spy = _AzureTransportSpy.instances[-1]
  assert spy.model_arg == "deploy-chat"
  assert spy.api_version_arg == "2024-02-01"
  assert spy.base_url_arg == "https://res.openai.azure.com"
  assert _TransportSpy.instances == []


def test_azure_transport_builds_sdk_client(monkeypatch):
  import openai

  transport = AzureOpenAITransport(
      base_url="https://res.openai.azure.com",
      model="my-embed-deployment",
      api_version="2024-02-01",
      api_key="azure-key",
  )
  assert isinstance(transport.client, openai.AzureOpenAI)
  # No explicit api_version/key: the OPENAI_API_VERSION and
  # AZURE_OPENAI_API_KEY env fallbacks apply (the transport omits both
  # kwargs when unset so the SDK resolves them itself; a placeholder
  # key would shadow nothing here but Azure still requires a
  # credential from somewhere).
  monkeypatch.setenv("OPENAI_API_VERSION", "2024-10-21")
  monkeypatch.setenv("AZURE_OPENAI_API_KEY", "env-azure-key")
  transport_env = AzureOpenAITransport(
      base_url="https://res.openai.azure.com",
      model="my-embed-deployment",
  )
  assert isinstance(transport_env.client, openai.AzureOpenAI)


def test_gateway_rejects_embed_transports_without_lane():
  profile = _profile({"llm": {"indexer_llm": {"model": "chat-model"}}})
  with pytest.raises(GatewayError, match="no embedding lane"):
    _gateway(profile, [_LaneFake("chat-model")], embed_transports=[_LaneFake("x")])
