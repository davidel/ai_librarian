"""Tests for multi-profile configuration (plan §5.1)."""

import pytest

from ai_librarian.config import ConfigError, load_config


def test_builtin_defaults():
  config = load_config(environ={})
  profile = config.llm_profile("indexer_llm")
  assert profile.model == "llama3.1:8b"
  assert profile.base_url == "http://localhost:11434/v1"
  assert profile.embedding_dimension == 768
  assert config.index_store_uri == "sqlite://~/.ai_librarian/index.db"


def test_provider_stack_resolution(tmp_path):
  config_file = tmp_path / "cfg.toml"
  config_file.write_text("[providers.openrouter]\n"
                         'base_url = "https://openrouter.ai/api/v1"\n'
                         'api_key_env = "OPENROUTER_API_KEY"\n'
                         "requests_per_minute = 90.0\n"
                         "\n"
                         "[llm.indexer_llm]\n"
                         'model = "openrouter:z-ai/glm-5.3-flash:floor,llama3.1:8b"\n')
  config = load_config(path=str(config_file), environ={"OPENROUTER_API_KEY": "sk-test"})
  profile = config.llm_profile("indexer_llm")
  assert len(profile.stack) == 2
  first = profile.stack[0]
  assert first.provider == "openrouter"
  assert first.base_url == "https://openrouter.ai/api/v1"
  assert first.api_key == "sk-test"
  assert first.model == "z-ai/glm-5.3-flash:floor"  # modifier passed verbatim
  assert first.requests_per_minute == 90.0
  second = profile.stack[1]
  assert second.provider is None
  assert second.model == "llama3.1:8b"
  assert second.base_url == "http://localhost:11434/v1"


def test_unknown_provider_is_loud():
  # `name:model:modifier` (>= 2 colons) with an unregistered head is a
  # typo'd provider reference -> loud error.
  with pytest.raises(ConfigError):
    load_config(environ={},
                overrides={"llm": {
                    "indexer_llm": {
                        "model": "nosuch:glm-4:floor"
                    }
                }})
  # Single-colon tags are Ollama-shaped model strings and stay verbatim.
  ok = load_config(environ={},
                   overrides={"llm": {
                       "indexer_llm": {
                           "model": "nosuch:glm-4"
                       }
                   }})
  assert ok.llm_profile("indexer_llm").stack[0].model == "nosuch:glm-4"


def test_bare_ollama_tag_stays_verbatim():
  config = load_config(environ={})
  profile = config.llm_profile("indexer_llm")
  assert profile.stack[0].model == "llama3.1:8b"
  assert profile.stack[0].provider is None


def test_env_overrides(tmp_path):
  config = load_config(
      environ={
          "AI_LIBRARIAN_LLM__INDEXER_LLM__MAX_TOKENS": "512",
          "AI_LIBRARIAN_SNAPSHOT_CACHE": "false",
          "AI_LIBRARIAN_INDEX_STORE_URI": "sqlite:///tmp/env.db",
      })
  assert config.llm_profile("indexer_llm").max_tokens == 512
  assert config.snapshot_cache is False
  assert config.index_store_uri == "sqlite:///tmp/env.db"


def test_cli_overrides_beat_env():
  config = load_config(environ={"AI_LIBRARIAN_SNAPSHOT_CACHE": "true"},
                       overrides={"snapshot_cache": False})
  assert config.snapshot_cache is False


def test_unknown_keys_are_loud():
  with pytest.raises(ConfigError):
    load_config(environ={}, overrides={"bogus_section": {"x": 1}})
  with pytest.raises(ConfigError):
    load_config(environ={}, overrides={"llm": {"indexer_llm": {"bogus_field": 1}}})


def test_yaml_config_file(tmp_path):
  config_file = tmp_path / "cfg.yaml"
  config_file.write_text("llm:\n"
                         "  query_llm:\n"
                         '    model: "qwen2.5:7b"\n'
                         "    max_tokens: 1024\n")
  config = load_config(path=str(config_file), environ={})
  profile = config.llm_profile("query_llm")
  assert profile.model == "qwen2.5:7b"
  assert profile.max_tokens == 1024


def test_unknown_profile_is_loud():
  config = load_config(environ={})
  with pytest.raises(ConfigError):
    config.llm_profile("rerank_llm")
