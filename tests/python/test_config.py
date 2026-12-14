"""Tests for multi-profile configuration."""

import json
import logging
import os

import pytest

from ai_librarian.config.errors import ConfigError
from ai_librarian.config.loader import load_config
from ai_librarian.config.overrides import (
    overrides_from_specs,
    parse_config_override,
)


def test_builtin_defaults():
  config = load_config(environ={})
  profile = config.llm_profile("indexer_llm")
  assert profile.model == "llama3.1:8b"
  assert profile.base_url == "http://localhost:11434/v1"
  assert profile.embedding_dimension == 768
  assert config.index_store_uri == "sqlite://~/.ai_librarian/index.db"
  # Environment (Part B) is disabled by default: no root, never install.
  assert config.environment_root == ""
  assert config.environment_policy == "never"
  assert config.environment_providers == []


def test_parse_config_override_types_and_fallback():
  """--config values: literal_eval for typed values, raw string for
  plain words (unquoted words must work: policy=fallback)."""
  assert parse_config_override("a.b.c=17") == (["a", "b", "c"], 17)
  assert parse_config_override("a.b.c=2.5") == (["a", "b", "c"], 2.5)
  assert parse_config_override("a.b.c=True") == (["a", "b", "c"], True)
  assert parse_config_override("websearch.policy=fallback") == (["websearch",
                                                                 "policy"], "fallback")
  assert parse_config_override('websearch.backends=["duckduckgo","yahoo"]') == ([
      "websearch", "backends"
  ], ["duckduckgo", "yahoo"])
  assert parse_config_override('store.uri="sqlite://x.db"') == (["store", "uri"],
                                                                "sqlite://x.db")


def test_parse_config_override_slash_path_keeps_dots():
  """A /-separated spec splits only on slashes: dots stay literal in
  every segment, so keys whose NAME contains a dot stay addressable
  (cfg["llm"]["indexer_llm.model"] here)."""
  keys, value = parse_config_override('llm/indexer_llm.model="openrouter:x"')
  assert keys == ["llm", "indexer_llm.model"]
  assert value == "openrouter:x"


def test_parse_config_override_errors():
  with pytest.raises(ConfigError, match="must be CFG_PATH=VALUE"):
    parse_config_override("noequals")
  with pytest.raises(ConfigError, match="empty or padded segment"):
    parse_config_override("a..b=1")
  with pytest.raises(ConfigError, match="empty or padded segment"):
    parse_config_override(" a.b=1")


def test_overrides_from_specs_nests_and_last_wins():
  tree = overrides_from_specs([
      "a.b=1",
      "a.b=2",
      "a.c.x=True",
      'websearch.policy="fallback"',
  ])
  assert tree == {
      "a": {
          "b": 2,
          "c": {
              "x": True
          },
      },
      "websearch": {
          "policy": "fallback"
      },
  }


def test_overrides_from_specs_scalar_collision():
  with pytest.raises(ConfigError, match="collides with a scalar"):
    overrides_from_specs(["a=1", "a.b=2"])


def test_load_config_overrides_win_over_file(tmp_path):
  config_file = tmp_path / "cfg.yaml"
  config_file.write_text("websearch:\n"
                         "  policy: never\n"
                         "  max_results: 5\n")
  config = load_config(path=str(config_file),
                       environ={},
                       overrides=overrides_from_specs(
                           ["websearch.policy=fallback", "websearch.max_results=9"]))
  assert config.websearch["policy"] == "fallback"
  assert config.websearch["max_results"] == 9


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


def test_env_overrides_accept_list_values():
  """N-17: env strings must reach list-typed keys (JSON array or CSV)."""
  json_form = load_config(environ={
      "AI_LIBRARIAN_WEBSEARCH__BACKENDS": '["tavily"]',
      "TAVILY_API_KEY": "k",
  })
  assert json_form.websearch["backends"] == ["tavily"]
  csv_form = load_config(
      environ={"AI_LIBRARIAN_WEBSEARCH__BACKENDS": "duckduckgo, yahoo"})
  assert csv_form.websearch["backends"] == ["duckduckgo", "yahoo"]
  paths = load_config(environ={"AI_LIBRARIAN_SOURCE_LOOKUP_PATHS": "/tmp/a, /tmp/b"})
  assert paths.source_lookup_paths == ["/tmp/a", "/tmp/b"]
  blank_entries_dropped = load_config(
      environ={"AI_LIBRARIAN_SOURCE_LOOKUP_PATHS": "/tmp/a,,/tmp/b"})
  assert blank_entries_dropped.source_lookup_paths == ["/tmp/a", "/tmp/b"]
  # Defaults still apply with no env.
  default = load_config(environ={})
  assert default.websearch["backends"] == ["duckduckgo", "yahoo"]


def test_env_list_json_must_parse():
  with pytest.raises(ConfigError):
    load_config(environ={"AI_LIBRARIAN_WEBSEARCH__BACKENDS": "[tavily]"})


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


def test_json_config_file(tmp_path):
  # JSON is a YAML subset, so .json configs load through the same
  # path as .yaml; quoted JSON strings stay strings ("yes" does not
  # become a YAML 1.1 boolean).
  config_file = tmp_path / "cfg.json"
  config_file.write_text(
      json.dumps({"llm": {
          "query_llm": {
              "model": "yes",
              "max_tokens": 1024,
          }
      }}))
  config = load_config(path=str(config_file), environ={})
  profile = config.llm_profile("query_llm")
  assert profile.model == "yes"
  assert profile.max_tokens == 1024


def test_unknown_profile_is_loud():
  config = load_config(environ={})
  with pytest.raises(ConfigError):
    config.llm_profile("rerank_llm")


def test_git_clone_defaults_allow_any_host_and_reject_file():
  config = load_config(environ={})
  assert config.git_clone_hosts == ["*"]
  assert config.git_allow_file_targets is False


def test_git_clone_hosts_shapes_and_validation(tmp_path):
  config_file = tmp_path / "cfg.yaml"
  config_file.write_text('git_clone_hosts: ["github.com", "gitlab.com"]\n'
                         "git_allow_file_targets: true\n")
  config = load_config(path=str(config_file), environ={})
  assert config.git_clone_hosts == ["github.com", "gitlab.com"]
  assert config.git_allow_file_targets is True
  # Scalar string form is accepted (same shapes as source_lookup_paths).
  config_file.write_text("git_clone_hosts: github.com\n")
  config = load_config(path=str(config_file), environ={})
  assert config.git_clone_hosts == ["github.com"]
  # Empty list is loud.
  config_file.write_text("git_clone_hosts: []\n")
  with pytest.raises(ConfigError, match="git_clone_hosts"):
    load_config(path=str(config_file), environ={})
  # Non-string entries are loud.
  config_file.write_text("git_clone_hosts: [1, 2]\n")
  with pytest.raises(ConfigError, match="git_clone_hosts"):
    load_config(path=str(config_file), environ={})


def test_git_clone_keys_via_environment():
  config = load_config(
      environ={
          "AI_LIBRARIAN_GIT_CLONE_HOSTS": '["github.com"]',
          "AI_LIBRARIAN_GIT_ALLOW_FILE_TARGETS": "true",
      })
  assert config.git_clone_hosts == ["github.com"]
  assert config.git_allow_file_targets is True
  config = load_config(
      environ={
          "AI_LIBRARIAN_GIT_CLONE_HOSTS": "github.com,gitlab.com",
          "AI_LIBRARIAN_GIT_ALLOW_FILE_TARGETS": "0",
      })
  assert config.git_clone_hosts == ["github.com", "gitlab.com"]
  assert config.git_allow_file_targets is False


def test_websearch_defaults_are_keyless_and_usable():
  """Default chain = the two keyless backends; default config never errors."""
  config = load_config(environ={})
  settings = config.websearch
  assert settings["policy"] == "fallback"
  assert settings["backends"] == ["duckduckgo", "yahoo"]
  assert settings["backend_keys"] == {}
  assert settings["brightdata_zone"] == ""
  assert settings["searxng_url"] == ""
  assert settings["max_results"] == 5
  assert settings["fetch_max_chars"] == 24000
  assert settings["timeout_s"] == 20.0
  assert settings["max_unknown_apis"] == 8


def test_websearch_env_keys_resolve_into_backend_keys():
  config = load_config(environ={
      "TAVILY_API_KEY": "tvly-1",
      "BRAVE_API_KEY": "brv-1",
      "GOOGLE_API_KEY": "g-1",
      "GOOGLE_CSE_ID": "cx-1",
      "SERPER_API_KEY": "sp-1",
      "SERPAPI_API_KEY": "sa-1",
      "BRIGHTDATA_API_KEY": "bd-1",
      "BRIGHTDATA_ZONE": "zone-a",
  },
                       overrides={
                           "websearch": {
                               "backends": [
                                   "tavily", "brave", "google", "serper", "serpapi",
                                   "brightdata"
                               ]
                           }
                       })
  settings = config.websearch
  assert settings["backends"] == [
      "tavily", "brave", "google", "serper", "serpapi", "brightdata"
  ]
  assert settings["backend_keys"] == {
      "tavily": "tvly-1",
      "brave": "brv-1",
      "google": "g-1",
      "google_cse_id": "cx-1",
      "serper": "sp-1",
      "serpapi": "sa-1",
      "brightdata": "bd-1",
  }
  assert settings["brightdata_zone"] == "zone-a"


def test_websearch_keyed_backend_without_key_is_dropped_with_warning(caplog):
  """A listed backend whose key is unset is an intention, not an error."""
  # CLI tests earlier in the session leave the root logger at ERROR, which
  # would suppress the warning before pytest's handler sees it.
  caplog.set_level(logging.WARNING)
  config = load_config(
      environ={},
      overrides={"websearch": {
          "backends": ["tavily", "duckduckgo", "brave"]
      }})
  assert config.websearch["backends"] == ["duckduckgo"]
  assert any("tavily" in record.message and "TAVILY_API_KEY" in record.message
             for record in caplog.records)


def test_websearch_google_without_cse_id_is_loud():
  with pytest.raises(ConfigError, match="GOOGLE_CSE_ID"):
    load_config(environ={"GOOGLE_API_KEY": "g-1"},
                overrides={"websearch": {
                    "backends": ["google"]
                }})


def test_websearch_searxng_requires_url():
  with pytest.raises(ConfigError, match="searxng_url"):
    load_config(environ={}, overrides={"websearch": {"backends": ["searxng"]}})
  ok = load_config(environ={},
                   overrides={
                       "websearch": {
                           "backends": ["searxng"],
                           "searxng_url": "http://localhost:8888"
                       }
                   })
  assert ok.websearch["backends"] == ["searxng"]
  assert ok.websearch["searxng_url"] == "http://localhost:8888"


def test_websearch_unknown_backend_and_unknown_field_are_loud():
  with pytest.raises(ConfigError, match="nosuch"):
    load_config(environ={}, overrides={"websearch": {"backends": ["nosuch"]}})
  with pytest.raises(ConfigError, match="bogus_field"):
    load_config(environ={}, overrides={"websearch": {"bogus_field": 1}})


def test_websearch_invalid_policy_is_loud():
  with pytest.raises(ConfigError, match="policy"):
    load_config(environ={}, overrides={"websearch": {"policy": "sometimes"}})


def test_websearch_all_keys_missing_is_loud():
  with pytest.raises(ConfigError, match="no usable backend"):
    load_config(environ={}, overrides={"websearch": {"backends": ["tavily"]}})


def test_websearch_numeric_fields_coerce():
  config = load_config(environ={},
                       overrides={
                           "websearch": {
                               "max_results": "7",
                               "fetch_max_chars": "1000",
                               "timeout_s": "2.5",
                               "max_unknown_apis": "3",
                           }
                       })
  settings = config.websearch
  assert settings["max_results"] == 7
  assert settings["fetch_max_chars"] == 1000
  assert settings["timeout_s"] == 2.5
  assert settings["max_unknown_apis"] == 3


def test_max_context_lines_config_env_and_validation():
  config = load_config(environ={}, overrides={"max_context_lines": 32})
  assert config.max_context_lines == 32
  config = load_config(environ={"AI_LIBRARIAN_MAX_CONTEXT_LINES": "24"})
  assert config.max_context_lines == 24
  with pytest.raises(ConfigError):
    load_config(environ={}, overrides={"max_context_lines": 0})
  with pytest.raises(ConfigError):
    load_config(environ={}, overrides={"max_context_lines": "lots"})


def test_max_summary_chars_config_env_and_validation():
  config = load_config(environ={}, overrides={"max_summary_chars": 450})
  assert config.max_summary_chars == 450
  config = load_config(environ={"AI_LIBRARIAN_MAX_SUMMARY_CHARS": "512"})
  assert config.max_summary_chars == 512
  with pytest.raises(ConfigError):
    load_config(environ={}, overrides={"max_summary_chars": 0})
  with pytest.raises(ConfigError):
    load_config(environ={}, overrides={"max_summary_chars": "lots"})


def test_websearch_zone_config_value_used_when_env_unset():
  config = load_config(environ={},
                       overrides={"websearch": {
                           "brightdata_zone": "from-config"
                       }})
  assert config.websearch["brightdata_zone"] == "from-config"
  config = load_config(environ={"BRIGHTDATA_ZONE": "from-env"},
                       overrides={"websearch": {
                           "brightdata_zone": "from-config"
                       }})
  assert config.websearch["brightdata_zone"] == "from-env"


def test_websearch_backend_urls_pass_through_when_valid():
  config = load_config(environ={},
                       overrides={
                           "websearch": {
                               "backends": ["tavily", "serper"],
                               "backend_urls": {
                                   "tavily": "http://127.0.0.1:9400/tavily/search",
                                   "serper": "http://10.0.0.5:9400/serper/search/",
                               }
                           }
                       })
  urls = config.websearch["backend_urls"]
  assert urls["tavily"] == "http://127.0.0.1:9400/tavily/search"
  # A trailing slash is stripped so endpoint concatenation stays clean.
  assert urls["serper"] == "http://10.0.0.5:9400/serper/search"


def test_websearch_backend_urls_reject_unknown_backend():
  with pytest.raises(ConfigError, match="not configured"):
    load_config(environ={},
                overrides={
                    "websearch": {
                        "backend_urls": {
                            "brave": "http://127.0.0.1:9400/brave/res/search",
                        }
                    }
                })


def test_websearch_backend_urls_reject_bad_url():
  for bad in ("ftp://x/search", "not-a-url", "//host/path"):
    with pytest.raises(ConfigError, match="absolute http"):
      load_config(environ={},
                  overrides={
                      "websearch": {
                          "backends": ["tavily"],
                          "backend_urls": {
                              "tavily": bad,
                          }
                      }
                  })


def test_config_file_yaml_is_loaded(tmp_path):
  config_file = tmp_path / "cfg.yaml"
  config_file.write_text("websearch:\n"
                         "  backends:\n"
                         "    - serper\n"
                         "  backend_urls:\n"
                         "    serper: http://127.0.0.1:9400/serper/search\n")
  config = load_config(environ={}, path=str(config_file))
  assert config.websearch["backends"] == ["serper"]
  assert (config.websearch["backend_urls"]["serper"] ==
          "http://127.0.0.1:9400/serper/search")
  assert config.websearch["backend_keys"]["serper"] == ""


def test_environment_defaults_and_overrides():
  # Relative roots resolve against the working directory.
  config = load_config(environ={},
                       overrides={
                           "environment": {
                               "root": "rel/env",
                               "install_policy": "auto",
                               "providers": [{
                                   "method": "deb",
                                   "name": "libfmt-dev",
                               }],
                           }
                       })
  assert config.environment_root.endswith(os.path.join("rel", "env"))
  assert os.path.isabs(config.environment_root)
  assert config.environment_policy == "auto"
  assert config.environment_providers == [{
      "method": "deb",
      "name": "libfmt-dev",
  }]


def test_environment_rejects_bad_policy_and_unknown_keys():
  with pytest.raises(ConfigError, match="install_policy"):
    load_config(environ={}, overrides={"environment": {"install_policy": "sometimes",}})
  with pytest.raises(ConfigError, match="Unknown environment fields"):
    load_config(environ={}, overrides={"environment": {"bogus": 1}})


def test_environment_providers_validation():
  with pytest.raises(ConfigError, match="environment.providers"):
    load_config(environ={}, overrides={"environment": {"providers": "nope"}})
  with pytest.raises(ConfigError, match="method and name"):
    load_config(environ={}, overrides={"environment": {"providers": [{"name": "x"}]}})
  with pytest.raises(ConfigError, match="method must be one of"):
    load_config(
        environ={},
        overrides={"environment": {
            "providers": [{
                "method": "curl",
                "name": "x",
            }]
        }})


def test_llm_round_budget_defaults_override_and_validation():
  # Built-in defaults: 3 corrective JSON rounds, 4 tool-loop rounds.
  profile = load_config(environ={}).llm_profile("indexer_llm")
  assert profile.json_retry_rounds == 3
  assert profile.max_tool_rounds == 4
  # Config overrides land on the profile and survive to_dict.
  config = load_config(environ={},
                       overrides={
                           "llm": {
                               "indexer_llm": {
                                   "json_retry_rounds": 5,
                                   "max_tool_rounds": 2,
                               },
                           },
                       })
  profile = config.llm_profile("indexer_llm")
  assert profile.json_retry_rounds == 5
  assert profile.max_tool_rounds == 2
  raw = profile.to_dict()
  assert raw["json_retry_rounds"] == 5
  assert raw["max_tool_rounds"] == 2
  # Env vars follow the established AI_LIBRARIAN_ mapping.
  config = load_config(
      environ={
          "AI_LIBRARIAN_LLM__INDEXER_LLM__JSON_RETRY_ROUNDS": "1",
          "AI_LIBRARIAN_LLM__INDEXER_LLM__MAX_TOOL_ROUNDS": "7",
      })
  profile = config.llm_profile("indexer_llm")
  assert profile.json_retry_rounds == 1
  assert profile.max_tool_rounds == 7
  # Validation: types must be integers, values must be >= 1.
  with pytest.raises(ConfigError):
    load_config(environ={},
                overrides={"llm": {
                    "indexer_llm": {
                        "json_retry_rounds": 0,
                    },
                }})
  with pytest.raises(ConfigError):
    load_config(environ={},
                overrides={"llm": {
                    "indexer_llm": {
                        "max_tool_rounds": "lots",
                    },
                }})
  with pytest.raises(ConfigError):
    load_config(environ={}, overrides={"llm": {"indexer_llm": {"nope": 1,},}})


def test_indexer_knobs_defaults_override_and_validation():
  config = load_config(environ={})
  assert config.indexer == {
      "deferred_retry_rounds": 2,
      "max_workers": 4,
      "parse_idle_timeout_s": 120.0,
      "parse_pool_size": 1,
      "compile_commands": "auto",
      "compile_db_timeout_s": 180,
      "compile_db_max_groups": 600,
      "compile_db_fallback_fatal": False,
  }
  # Partial YAML override keeps the unset siblings at their defaults.
  config = load_config(environ={}, overrides={"indexer": {"max_workers": 8,}})
  assert config.indexer == {
      "deferred_retry_rounds": 2,
      "max_workers": 8,
      "parse_idle_timeout_s": 120.0,
      "parse_pool_size": 1,
      "compile_commands": "auto",
      "compile_db_timeout_s": 180,
      "compile_db_max_groups": 600,
      "compile_db_fallback_fatal": False,
  }
  # Parse-idle watchdog override: seconds of silence, positive float.
  config = load_config(environ={}, overrides={"indexer": {"parse_idle_timeout_s": 60}})
  assert config.indexer["parse_idle_timeout_s"] == 60.0
  # Pool size: how many persistent parse children the run keeps warm.
  config = load_config(environ={}, overrides={"indexer": {"parse_pool_size": 3}})
  assert config.indexer["parse_pool_size"] == 3
  # Unknown key names the allowed set; invalid values are loud.
  with pytest.raises(ConfigError, match="allowed: .*deferred_retry_rounds"):
    load_config(environ={}, overrides={"indexer": {"retry_rounds": 2}})
  with pytest.raises(ConfigError, match="deferred_retry_rounds must be non-negative"):
    load_config(environ={}, overrides={"indexer": {"deferred_retry_rounds": -1}})
  with pytest.raises(ConfigError, match="max_workers must be a positive"):
    load_config(environ={}, overrides={"indexer": {"max_workers": 0}})
  with pytest.raises(ConfigError, match="parse_idle_timeout_s must be positive"):
    load_config(environ={}, overrides={"indexer": {"parse_idle_timeout_s": 0}})
  with pytest.raises(ConfigError, match="parse_pool_size must be a positive"):
    load_config(environ={}, overrides={"indexer": {"parse_pool_size": 0}})


def test_compile_commands_knobs_defaults_override_and_validation():
  # Defaults: auto mode, 180s configure budget, 600-group cap.
  config = load_config(environ={})
  assert config.indexer["compile_commands"] == "auto"
  assert config.indexer["compile_db_timeout_s"] == 180
  assert config.indexer["compile_db_max_groups"] == 600
  # YAML override: pinned explicit DB path.
  config = load_config(
      environ={},
      overrides={"indexer": {
          "compile_commands": "/opt/db/compile_commands.json"
      }})
  assert config.indexer["compile_commands"] == "/opt/db/compile_commands.json"
  # YAML override: off disables discovery and generation entirely.
  config = load_config(environ={}, overrides={"indexer": {"compile_commands": "off"}})
  assert config.indexer["compile_commands"] == "off"
  # Budget and cap override.
  config = load_config(
      environ={},
      overrides={"indexer": {
          "compile_db_timeout_s": 60,
          "compile_db_max_groups": 512
      }})
  assert config.indexer["compile_db_timeout_s"] == 60
  assert config.indexer["compile_db_max_groups"] == 512
  # Import-time env defaults (the lowest-precedence layer).
  import ai_librarian.config.defaults as config_module
  assert config_module.INDEXER_COMPILE_DB_TIMEOUT_S == 180
  assert config_module.INDEXER_COMPILE_DB_MAX_GROUPS == 600
  # Fallback escalation switch: bool parsed from config; unknown keys
  # and non-bool values are loud.
  config = load_config(environ={},
                       overrides={"indexer": {
                           "compile_db_fallback_fatal": True
                       }})
  assert config.indexer["compile_db_fallback_fatal"] is True
  with pytest.raises(ConfigError, match="compile_db_fallback_fatal"):
    load_config(environ={},
                overrides={"indexer": {
                    "compile_db_fallback_fatal": "lots"
                }})
  # Validation: mode value, budget, and cap are all loud.
  with pytest.raises(ConfigError, match="compile_commands must be"):
    load_config(environ={}, overrides={"indexer": {"compile_commands": "yes"}})
  with pytest.raises(ConfigError, match="compile_db_timeout_s must be a positive"):
    load_config(environ={}, overrides={"indexer": {"compile_db_timeout_s": 0}})
  with pytest.raises(ConfigError, match="compile_db_max_groups must be a positive"):
    load_config(environ={}, overrides={"indexer": {"compile_db_max_groups": 0}})


def test_query_knobs_defaults_override_and_validation():
  config = load_config(environ={})
  assert config.query == {"recall_limit": 50, "rerank_pool": 20, "search_limit": 10}
  # Partial YAML override keeps the unset siblings at their defaults.
  config = load_config(environ={},
                       overrides={"query": {
                           "recall_limit": 100,
                           "search_limit": 3,
                       }})
  assert config.query == {"recall_limit": 100, "rerank_pool": 20, "search_limit": 3}
  # Env mapping follows the established AI_LIBRARIAN_ __ path scheme.
  config = load_config(environ={"AI_LIBRARIAN_QUERY__RECALL_LIMIT": "128"})
  assert config.query["recall_limit"] == 128
  # Validation: positive integers only, unknown keys rejected.
  with pytest.raises(ConfigError):
    load_config(environ={}, overrides={"query": {"recall_limit": 0}})
  with pytest.raises(ConfigError):
    load_config(environ={}, overrides={"query": {"rerank_pool": "lots"}})
  with pytest.raises(ConfigError):
    load_config(environ={}, overrides={"query": {"unknown_knob": 1}})


def test_env_value_unset_set_and_malformed(monkeypatch):
  import ai_librarian.config.env as config_module

  # Unset (and empty string, treated as unset) fall back to defval.
  assert config_module.env_value("DEFAULT_NOPE_INT", int, 7) == 7
  monkeypatch.setenv("DEFAULT_NOPE_INT", "")
  assert config_module.env_value("DEFAULT_NOPE_INT", int, 7) == 7
  assert config_module.env_value("DEFAULT_NOPE_STR", str, "x") == "x"
  assert config_module.env_value("DEFAULT_NOPE_FLOAT", float, 1.5) == 1.5
  # A set value is coerced by the caller-chosen converter.
  monkeypatch.setenv("DEFAULT_NOPE_INT", "42")
  monkeypatch.setenv("DEFAULT_NOPE_STR", "hello")
  monkeypatch.setenv("DEFAULT_NOPE_FLOAT", "2.5")
  assert config_module.env_value("DEFAULT_NOPE_INT", int, 7) == 42
  assert config_module.env_value("DEFAULT_NOPE_STR", str, "x") == "hello"
  assert config_module.env_value("DEFAULT_NOPE_FLOAT", float, 1.5) == 2.5
  # Any string-building callable works; one env var can be read under
  # different converters.
  monkeypatch.setenv("DEFAULT_NOPE_STR", "2.5")
  assert config_module.env_value("DEFAULT_NOPE_STR", float, 0.0) == 2.5
  assert config_module.env_value("DEFAULT_NOPE_STR", str, "") == "2.5"
  # Malformed values fail loudly instead of being silently ignored.
  monkeypatch.setenv("DEFAULT_NOPE_INT", "lots")
  with pytest.raises(ConfigError, match="DEFAULT_NOPE_INT"):
    config_module.env_value("DEFAULT_NOPE_INT", int, 7)
  monkeypatch.setenv("DEFAULT_NOPE_FLOAT", "fast")
  with pytest.raises(ConfigError, match="DEFAULT_NOPE_FLOAT"):
    config_module.env_value("DEFAULT_NOPE_FLOAT", float, 1.5)


def test_default_constants_read_environment_at_import():
  """The domain-prefixed default constants are env-resolved at import time.

  Proven in a subprocess on purpose: an in-process module reload would
  re-create the config module's class objects and leave every other
  test module holding stale pre-reload bindings (a classic reload
  hazard). A child interpreter with a patched environment observes the
  constants without touching this process.
  """
  import json
  import os
  import subprocess
  import sys

  env = dict(os.environ)
  env.update({
      "QUERY_RECALL_LIMIT": "128",
      "LLM_JSON_RETRY_ROUNDS": "2",
      "LLM_MODEL": "test:model",
      "WS_FETCH_MAX_CHARS": "1234",
      "INDEXER_MAX_WORKERS": "9",
      "INDEXER_DEFERRED_RETRY_ROUNDS": "7",
  })
  probe = ("import json; from ai_librarian.config import defaults;"
           "print(json.dumps({"
           "'recall': defaults.QUERY_RECALL_LIMIT,"
           "'json_rounds': defaults.LLM_JSON_RETRY_ROUNDS,"
           "'model': defaults.LLM_MODEL,"
           "'fetch_max_chars': defaults.DEFAULTS['websearch']['fetch_max_chars'],"
           "'query_recall': defaults.DEFAULTS['query']['recall_limit'],"
           "'indexer_workers': defaults.DEFAULTS['indexer']['max_workers'],"
           "'indexer_rounds': defaults.DEFAULTS['indexer']['deferred_retry_rounds']}))")
  proc = subprocess.run([sys.executable, "-c", probe],
                        env=env,
                        capture_output=True,
                        text=True,
                        check=True)
  observed = json.loads(proc.stdout)
  assert observed["recall"] == 128
  assert observed["json_rounds"] == 2
  assert observed["model"] == "test:model"
  assert observed["fetch_max_chars"] == 1234
  # The query defaults table resolves from the same constants — no
  # duplicated literals anywhere.
  assert observed["query_recall"] == 128
  assert observed["indexer_workers"] == 9
  assert observed["indexer_rounds"] == 7
