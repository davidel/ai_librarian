"""Tests for the CLI: index + auto-index, cap, failure-tally exit.

All LLM behavior scripted; package fixtures are tmpdir trees located
via configured source roots. Exercises `main(argv)` end to end —
the same entry the console script binds. Store/gateway construction
is swapped for scripted doubles through monkeypatching.
"""

import json
import os

import pytest
import yaml

from ai_librarian.cli import main
from ai_librarian.config.errors import ConfigError
from ai_librarian.llm.transport import FakeLLM, TransportError
from ai_librarian.models import PackageRecord, SourceCoordinate, SymbolMetadata
from ai_librarian.storage.sqlite_store import SQLiteIndexStore

__all__ = []

_SUMMARY = {
    "summary": "s",
    "parameters_desc": {
        "x": "a value"
    },
    "returns_desc": "r",
    "keywords": ["kw"]
}


def _write(root, relpath, content):
  full = os.path.join(root, *relpath.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(content)


def _make_lib(root, name, imports=""):
  """A small two-module library under ``root/<name>/``."""
  _write(root, f"{name}/mod_a.py", imports + "def helper(x):\n    return x + 1\n")
  _write(
      root, f"{name}/mod_b.py", f"import {name}.mod_a\n\n\ndef caller(y):\n"
      f"    return {name}.mod_a.helper(y)\n")
  return os.path.join(root, name)


_INSTALL_SPEC = {
    "method": "pip",
    "commands": ["pip install ."],
    "import_snippet": "",
    "prerequisites": [],
    "derived_from": [],
}


def _patch_cli(monkeypatch, transport, db_path, source_roots=(), cap=5):
  """Swap the CLI's store/gateway/config for test doubles.

  * `_open_store` -> a FAKE_DIM-wide SQLite store at ``db_path``.
  * `_open_gateway` -> the scripted transport.
  * `load_config` -> a config with the given source roots + cap.
  """
  import ai_librarian.cli as cli
  from ai_librarian.config.loader import load_config as real_load_config

  def fake_open_store(config):
    return SQLiteIndexStore(uri=db_path, embedding_dimension=FakeLLM.FAKE_DIM)

  def fake_open_gateway(config):
    from ai_librarian.llm.gateway import LLMGateway
    profile = config.llm_profile("indexer_llm")
    profile.embedding["dimension"] = FakeLLM.FAKE_DIM
    return LLMGateway(profile,
                      transports=[transport],
                      retry_min_wait_s=0.1,
                      retry_max_wait_s=1.0)

  import ai_librarian.service as service
  monkeypatch.setattr(service, "open_store", fake_open_store)
  monkeypatch.setattr(service, "open_gateway", fake_open_gateway)
  monkeypatch.setattr(
      cli, "load_config",
      lambda *a, **kw: real_load_config(environ={},
                                        overrides={
                                            "llm": {
                                                "indexer_llm": {
                                                    "model": "m1"
                                                },
                                                "query_llm": {
                                                    "model": "m1"
                                                },
                                            },
                                            "source_lookup_paths": list(source_roots),
                                            "auto_index_max_packages": cap,
                                        }))


def _open_db(db_path):
  return SQLiteIndexStore(uri=db_path, embedding_dimension=FakeLLM.FAKE_DIM)


def test_index_one_reuses_injected_gateway_and_websearch_tools(tmp_path, monkeypatch):
  """R-05: services are shared across packages, not rebuilt per package.

  Two libraries are indexed through `main`; a spy wrapper around
  `IndexPipeline` records the gateway/searcher identities. The spy is
  public-API-only (it delegates to the real class), and `_open_gateway`
  is monkeypatched to a counting double so the test can prove that a
  second gateway is never constructed.
  """
  roots = str(tmp_path / "A" / "B")
  os.makedirs(roots)
  lib_a = _make_lib(roots, "lib_a")
  lib_b = _make_lib(roots, "lib_b")
  db = str(tmp_path / "index.db")
  transport = FakeLLM(model="m1")
  for _ in range(6):
    transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))
    for _ in range(8):
      transport.queue("m1", json.dumps(dict(_SUMMARY)))
  import ai_librarian.cli as cli
  import ai_librarian.service as service

  def real_open_gateway(config):
    from ai_librarian.llm.gateway import LLMGateway
    profile = config.llm_profile("indexer_llm")
    profile.embedding["dimension"] = FakeLLM.FAKE_DIM
    return LLMGateway(profile,
                      transports=[transport],
                      retry_min_wait_s=0.1,
                      retry_max_wait_s=1.0)

  gateway_count = []

  def fake_open_gateway(config):
    gateway_count.append(1)
    return real_open_gateway(config)

  seen = []

  real_pipeline = cli.IndexPipeline

  def spy_pipeline(store, gateway, *args, **kwargs):
    seen.append((id(gateway), id(kwargs["web_searcher"])))
    return real_pipeline(store, gateway, *args, **kwargs)

  _patch_cli(monkeypatch, transport, db, source_roots=[roots])
  monkeypatch.setattr(service, "open_gateway", fake_open_gateway)
  monkeypatch.setattr(cli, "IndexPipeline", spy_pipeline)
  code = main(["--log_level", "error", "index", lib_a, lib_b])
  assert code == 0
  assert len(seen) == 2, "both packages must have gone through a pipeline"
  assert seen[0] == seen[1], (
      "the same gateway and websearcher pair must be shared across packages")
  assert len(gateway_count) == 1, (
      "the gateway must be constructed once per run, not once per package")


def test_index_local_path_indexes_and_persists(tmp_path, monkeypatch):
  roots = str(tmp_path / "A" / "B")
  os.makedirs(roots)
  lib = _make_lib(roots, "mylib")
  db = str(tmp_path / "index.db")
  transport = FakeLLM(model="m1")
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))
  for _ in range(8):
    transport.queue("m1", json.dumps(dict(_SUMMARY)))
  _patch_cli(monkeypatch, transport, db, source_roots=[roots])
  code = main(["--log_level", "error", "index", lib])
  assert code == 0
  store = _open_db(db)
  stored = store.get("symbol", "local:mylib|mod_a.helper")
  assert stored and stored["summary"]
  assert store.kind_size("package") == 1
  store.close()


class _FallbackPipelineStub:
  """Public-API pipeline double: real signature, canned run stats.

  Lets the CLI's compile-db fallback escalation loop be exercised
  hermetically (no clang session) while every other stage — source
  loading, install-spec LLM call, store, tally — runs for real.
  """

  def __init__(self, *args, **kwargs):
    pass

  def run(self):
    return {
        "symbols": 2,
        "llm_calls": 1,
        "websearch_calls": 0,
        "compile_db_fallbacks": [("generate-failed", "ws/root")],
        "flag_source": "heuristic",
    }


def _patch_cli_fatal(monkeypatch, transport, db_path, roots, fatal):
  """`_patch_cli` plus a fatal-or-not `indexer.compile_db_fallback_fatal`."""
  import ai_librarian.cli as cli
  from ai_librarian.config.loader import load_config as real_load_config

  def fake_open_store(config):
    return SQLiteIndexStore(uri=db_path, embedding_dimension=FakeLLM.FAKE_DIM)

  def fake_open_gateway(config):
    from ai_librarian.llm.gateway import LLMGateway
    profile = config.llm_profile("indexer_llm")
    profile.embedding["dimension"] = FakeLLM.FAKE_DIM
    return LLMGateway(profile,
                      transports=[transport],
                      retry_min_wait_s=0.1,
                      retry_max_wait_s=1.0)

  import ai_librarian.service as service
  monkeypatch.setattr(service, "open_store", fake_open_store)
  monkeypatch.setattr(service, "open_gateway", fake_open_gateway)
  monkeypatch.setattr(
      cli, "load_config",
      lambda *a, **kw: real_load_config(environ={},
                                        overrides={
                                            "llm": {
                                                "indexer_llm": {
                                                    "model": "m1"
                                                },
                                            },
                                            "source_lookup_paths": [roots],
                                            "indexer": {
                                                "compile_db_fallback_fatal": fatal,
                                            },
                                        }))
  monkeypatch.setattr(cli, "IndexPipeline", _FallbackPipelineStub)


def test_index_tallies_compile_db_fallback_when_fatal(tmp_path, monkeypatch):
  """compile-db fallback + indexer.compile_db_fallback_fatal=true: the
  degradation is escalated into a tally failure (exit code 1), for
  deployments that must never index with guessed flags."""
  roots = str(tmp_path / "A" / "B")
  os.makedirs(roots)
  lib = _make_lib(roots, "mylib")
  db = str(tmp_path / "index.db")
  transport = FakeLLM(model="m1")
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))
  _patch_cli_fatal(monkeypatch, transport, db, roots, fatal=True)
  code = main(["--log_level", "error", "index", lib])
  assert code == 1  # FailureTally: escalated compile-db fallback


def test_index_compile_db_fallback_warn_only_by_default(tmp_path, monkeypatch):
  """Default (fatal=false): the same degradation is warned at
  point of occurrence and on the run summary, but the run exits 0 — a
  heuristic fallback is an honest degradation, not a failure."""
  roots = str(tmp_path / "A" / "B")
  os.makedirs(roots)
  lib = _make_lib(roots, "mylib")
  db = str(tmp_path / "index.db")
  transport = FakeLLM(model="m1")
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))
  _patch_cli_fatal(monkeypatch, transport, db, roots, fatal=False)
  code = main(["--log_level", "error", "index", lib])
  assert code == 0


def test_index_llm_failure_exits_2_with_deferred(tmp_path, monkeypatch):
  """Summaries failing mid-run must not lose the parsed package: exit
  2 (completed with deferrals), structural rows and the package
  record persisted, store searchable."""
  roots = str(tmp_path / "A" / "B")
  os.makedirs(roots)
  lib = _make_lib(roots, "mylib")
  db = str(tmp_path / "index.db")
  transport = FakeLLM(model="m1")
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))
  transport.queue_error("m1", TransportError("dead"))
  _patch_cli(monkeypatch, transport, db, source_roots=[roots])
  code = main(["--log_level", "error", "index", lib])
  assert code == 2
  store = _open_db(db)
  stored = store.get("symbol", "local:mylib|mod_a.helper")
  assert stored is not None, "structural row must survive the failure"
  assert stored.get("summary") in (None, "")
  assert store.kind_size("package") == 1
  ledger = store.get("symbol", "pkg:local:mylib:deferred")
  assert ledger, "deferred ledger must persist for the repair run"
  store.close()


def test_index_rerun_repairs_deferred_and_exits_0(tmp_path, monkeypatch):
  """The repair contract end to end: re-running the same target with
  a healthy transport completes the deferred items (summaries +
  vectors), clears the ledger, and flips the exit code to 0."""
  roots = str(tmp_path / "A" / "B")
  os.makedirs(roots)
  lib = _make_lib(roots, "mylib")
  db = str(tmp_path / "index.db")
  dead = FakeLLM(model="m1")
  dead.queue("m1", json.dumps(dict(_INSTALL_SPEC)))
  dead.queue_error("m1", TransportError("dead"))
  _patch_cli(monkeypatch, dead, db, source_roots=[roots])
  assert main(["--log_level", "error", "index", lib]) == 2
  healthy = FakeLLM(model="m1")
  healthy.queue("m1", json.dumps(dict(_INSTALL_SPEC)))
  for _ in range(4):
    healthy.queue("m1", json.dumps(dict(_SUMMARY)))
  _patch_cli(monkeypatch, healthy, db, source_roots=[roots])
  code = main(["--log_level", "error", "index", lib])
  assert code == 0
  store = _open_db(db)
  stored = store.get("symbol", "local:mylib|mod_a.helper")
  assert stored and stored["summary"]
  assert store.get("symbol", "pkg:local:mylib:deferred") is None
  store.close()


class _StopAfterLoad(Exception):
  """Sentinel: stop main() right after load_config was called."""


def test_cli_config_override_specs_reach_load_config(tmp_path, monkeypatch):
  """Contract: `--config CFG=VALUE` specs are parsed and handed to
  load_config as the overrides kwarg (and --config-file as path).
  The recorder raises before any store or gateway is touched."""
  import ai_librarian.cli as cli

  recorded = {}

  def recorder(**kwargs):
    recorded.update(kwargs)
    raise _StopAfterLoad()

  monkeypatch.setattr(cli, "load_config", recorder)
  config_file = tmp_path / "cfg.yaml"
  # --config must come AFTER the subcommand/positionals: with nargs="+"
  # argparse consumes every token that follows it.
  argv = [
      "--log_level",
      "error",
      "--config-file",
      str(config_file),
      "index",
      str(tmp_path / "whatever"),
      "--config",
      "websearch.max_results=9",
      "websearch.policy=fallback",
  ]
  with pytest.raises(_StopAfterLoad):
    cli.main(argv)
  assert recorded["path"] == str(config_file)
  assert recorded["overrides"] == {
      "websearch": {
          "max_results": 9,
          "policy": "fallback",
      },
  }


def test_cli_config_bad_spec_raises_config_error(monkeypatch, tmp_path):
  """A malformed CFG_PATH=VALUE fails fast with ConfigError."""
  import ai_librarian.cli as cli

  monkeypatch.setattr(cli, "load_config", lambda **kwargs:
                      (_ for _ in ()).throw(_StopAfterLoad()))
  with pytest.raises(ConfigError):
    cli.main(["--log_level", "error", "index", "-", "--config", "noequals"])


def test_index_missing_target_tallies_failure(tmp_path, monkeypatch):
  db = str(tmp_path / "index.db")
  _patch_cli(monkeypatch, FakeLLM(model="m1"), db)
  code = main([
      "--log_level",
      "error",
      "index",
      str(tmp_path / "does-not-exist"),
  ])
  assert code == 1  # FailureTally: source-load failure -> exit 1


def _two_libs_tree(tmp_path):
  """``app`` imports ``mylib``; both live under one source root.

  ``app/mod_a.py`` imports ``mylib`` (EXTERNAL to app, INTERNAL once
  mylib is indexed); auto-indexing ``app`` must discover ``mylib`` in
  the source roots, index it, then reach the fixpoint.
  """
  roots = tmp_path / "roots"
  _make_lib(str(roots), "mylib")
  _write(str(roots), "app/mod_a.py",
         "import mylib\n\n\ndef use(x):\n    return mylib.helper(x)\n")
  _write(str(roots), "app/mod_b.py", "x = 1\n")
  return str(roots)


def test_auto_index_recurses_into_dependency(tmp_path, monkeypatch):
  roots = _two_libs_tree(tmp_path)
  db = str(tmp_path / "index.db")
  transport = FakeLLM(model="m1")
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))  # app
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))  # mylib
  for _ in range(32):
    transport.queue("m1", json.dumps(dict(_SUMMARY)))
  _patch_cli(monkeypatch, transport, db, source_roots=[roots])
  code = main([
      "--log_level",
      "error",
      "auto-index",
      os.path.join(roots, "app"),
  ])
  assert code == 0
  store = _open_db(db)
  assert store.get("symbol", "local:app|mod_a.use") is not None
  assert store.get("symbol", "local:mylib|mod_a.helper") is not None
  assert store.kind_size("package") == 2
  store.close()


def test_auto_index_discovers_provider_from_env_root_only(tmp_path, monkeypatch):
  """``app`` imports ``mylib``, which lives only under an env root.

  The provider is reachable solely through ``--env-root`` (never in
  ``source_lookup_paths``): auto-index must still discover it via
  the effective lookup ladder, index it, and complete ``app`` —
  including deriving its package identity for verdict readback.
  """
  roots = tmp_path / "roots"
  env_root = tmp_path / "env"
  _make_lib(str(env_root / "src"), "mylib")
  _write(str(roots), "app/mod_a.py",
         "import mylib\n\n\ndef use(x):\n    return mylib.helper(x)\n")
  _write(str(roots), "app/mod_b.py", "import app.mod_a\n")
  transport = FakeLLM(model="m1")
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))  # app
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))  # mylib
  for _ in range(32):
    transport.queue("m1", json.dumps(dict(_SUMMARY)))
  db = str(tmp_path / "index.db")
  _patch_cli(monkeypatch, transport, db, source_roots=[str(roots)])
  code = main([
      "--log_level",
      "error",
      "auto-index",
      os.path.join(str(roots), "app"),
      "--env-root",
      str(env_root),
  ])
  assert code == 0
  store = _open_db(db)
  assert store.get("symbol", "local:app|mod_a.use") is not None
  assert store.get("symbol", "local:mylib|mod_a.helper") is not None
  assert store.get("package", "local:mylib") is not None
  store.close()


def test_auto_index_cap_stops_discovery_but_completes_retry(tmp_path, monkeypatch):
  roots = _two_libs_tree(tmp_path)
  db = str(tmp_path / "index.db")
  transport = FakeLLM(model="m1")
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))  # app
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))  # mylib
  for _ in range(32):
    transport.queue("m1", json.dumps(dict(_SUMMARY)))
  _patch_cli(monkeypatch, transport, db, source_roots=[roots], cap=1)
  code = main([
      "--log_level",
      "error",
      "auto-index",
      os.path.join(roots, "app"),
  ])
  # cap=1: after app's first (deferred) attempt and mylib's indexing,
  # discovery stops (cap reached), but the retry pass may still
  # complete app — a retry is not new discovery work. The run ends
  # green with both packages indexed.
  assert code == 0
  store = _open_db(db)
  assert store.get("symbol", "local:app|mod_a.use") is not None
  assert store.get("symbol", "local:mylib|mod_a.helper") is not None
  store.close()


def test_mixed_run_continues_after_failure(tmp_path, monkeypatch):
  roots = str(tmp_path / "A" / "B")
  os.makedirs(roots)
  lib = _make_lib(roots, "goodlib")
  missing = str(tmp_path / "nope")
  db = str(tmp_path / "index.db")
  transport = FakeLLM(model="m1")
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))
  for _ in range(8):
    transport.queue("m1", json.dumps(dict(_SUMMARY)))
  _patch_cli(monkeypatch, transport, db, source_roots=[roots])
  code = main(["--log_level", "error", "index", missing, lib])
  # The failed target tallies; the good target still indexes; exit 1
  # reflects the tally.
  assert code == 1
  store = _open_db(db)
  assert store.get("symbol", "local:goodlib|mod_a.helper") is not None
  store.close()


def test_config_source_roots_roundtrip():
  from ai_librarian.config.loader import load_config
  config = load_config(environ={}, overrides={"source_lookup_paths": ["/A/B", "/X/Y"]})
  assert config.source_lookup_paths == ["/A/B", "/X/Y"]


def _index_lib_for_queries(tmp_path, monkeypatch):
  """Index the two-module fixture library; returns (lib_path, db)."""
  roots = str(tmp_path / "A" / "B")
  os.makedirs(roots, exist_ok=True)
  lib = _make_lib(roots, "mylib")
  db = str(tmp_path / "index.db")
  transport = FakeLLM(model="m1")
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))
  for _ in range(8):
    transport.queue("m1", json.dumps(dict(_SUMMARY)))
  _patch_cli(monkeypatch, transport, db, source_roots=[roots])
  code = main(["--log_level", "error", "index", lib])
  assert code == 0
  return lib, db


def test_search_subcommand_json(tmp_path, monkeypatch, capsys):
  _index_lib_for_queries(tmp_path, monkeypatch)
  out_path = str(tmp_path / "results.json")
  code = main([
      "--log_level", "error", "search", "helper", "--lang", "python", "--no-rewrite",
      "--no-rerank", "--limit", "5", "--output", out_path
  ])
  assert code == 0
  assert capsys.readouterr().out == ""
  with open(out_path, encoding="utf-8") as handle:
    results = json.load(handle)
  names = [r["qualified_name"] for r in results]
  assert any(n.endswith("helper") for n in names)
  assert "source_text" not in results[0]


def test_search_subcommand_yaml(tmp_path, monkeypatch, capsys):
  _index_lib_for_queries(tmp_path, monkeypatch)
  json_path = str(tmp_path / "results.json")
  yaml_path = str(tmp_path / "results.yaml")
  search_args = [
      "--log_level", "error", "search", "helper", "--lang", "python", "--no-rewrite",
      "--no-rerank", "--limit", "5"
  ]
  assert main(search_args + ["--output", json_path]) == 0
  assert main(search_args + ["--output", yaml_path]) == 0
  assert capsys.readouterr().out == ""
  with open(json_path, encoding="utf-8") as handle:
    expected = json.load(handle)
  with open(yaml_path, encoding="utf-8") as handle:
    assert yaml.safe_load(handle.read()) == expected


def test_search_subcommand_text_output(tmp_path, monkeypatch, capsys):
  _index_lib_for_queries(tmp_path, monkeypatch)
  out_path = str(tmp_path / "results.txt")
  code = main([
      "--log_level", "error", "search", "helper", "--lang", "python", "--no-rewrite",
      "--no-rerank", "--limit", "5", "--output", out_path
  ])
  assert code == 0
  assert capsys.readouterr().out == ""
  with open(out_path, encoding="utf-8") as handle:
    text = handle.read()
  assert "helper" in text
  assert "No matches" not in text


def test_search_subcommand_output_extension_rejected(tmp_path, monkeypatch):
  _index_lib_for_queries(tmp_path, monkeypatch)
  out_path = str(tmp_path / "results.csv")
  with pytest.raises(SystemExit) as excinfo:
    main([
        "--log_level", "error", "search", "helper", "--lang", "python", "--no-rewrite",
        "--no-rerank", "--output", out_path
    ])
  assert excinfo.value.code == 2
  assert not os.path.exists(out_path)


def test_search_subcommand_json_flag_removed(tmp_path, monkeypatch):
  _index_lib_for_queries(tmp_path, monkeypatch)
  with pytest.raises(SystemExit) as excinfo:
    main([
        "--log_level", "error", "search", "helper", "--lang", "python", "--no-rewrite",
        "--no-rerank", "--json"
    ])
  assert excinfo.value.code == 2


def test_search_subcommand_table_output(tmp_path, monkeypatch, capsys):
  _index_lib_for_queries(tmp_path, monkeypatch)
  code = main([
      "--log_level", "error", "search", "helper", "--lang", "python", "--no-rewrite",
      "--no-rerank"
  ])
  assert code == 0
  out = capsys.readouterr().out
  assert "helper" in out
  assert "No matches" not in out


def test_search_empty_index_errors_and_exits_1(tmp_path, monkeypatch, capsys):
  db = str(tmp_path / "index.db")
  _patch_cli(monkeypatch, FakeLLM(model="m1"), db)
  code = main([
      "--log_level", "error", "search", "anything", "--lang", "python", "--no-rewrite",
      "--no-rerank"
  ])
  captured = capsys.readouterr()
  assert code == 1
  assert "index is empty" in captured.err


def test_fetch_source_subcommand_local(tmp_path, monkeypatch, capsys):
  db = str(tmp_path / "index.db")
  _patch_cli(monkeypatch, FakeLLM(model="m1"), db)
  # Seed the same symbol shape the indexer persists, through the store
  # the CLI's _open_store double opens.
  store = SQLiteIndexStore(uri=db, embedding_dimension=FakeLLM.FAKE_DIM)
  store.upsert_package(
      PackageRecord(package_id="local:mylib",
                    name="mylib",
                    version="v1",
                    language="python",
                    origin_type="local",
                    root_folder_name="mylib"))
  store.upsert_symbol(
      SymbolMetadata(symbol_id="local:mylib|helper",
                     package_id="local:mylib",
                     language="python",
                     kind="function",
                     qualified_name="helper",
                     signature="def helper(x): ...",
                     summary="adds one",
                     parameters_desc={},
                     coordinates=SourceCoordinate(package_id="local:mylib",
                                                  version="v1",
                                                  relative_path="mod_a.py",
                                                  start_line=1,
                                                  end_line=2,
                                                  ast_hash="ast-h")))
  store.put_file("local:mylib", "mod_a.py", "def helper(x):\n    return x + 1\n")
  store.close()
  out_path = str(tmp_path / "fetch.json")
  code = main([
      "--log_level", "error", "fetch-source", "local:mylib|helper", "--output", out_path
  ])
  captured = capsys.readouterr()
  assert code == 0
  assert captured.out == ""
  with open(out_path, encoding="utf-8") as handle:
    result = json.load(handle)
  assert result["source_text"] == "def helper(x):\n    return x + 1\n"
  assert result["source_location"] == "index"


def test_fetch_source_yaml_output(tmp_path, monkeypatch, capsys):
  db = str(tmp_path / "index.db")
  _patch_cli(monkeypatch, FakeLLM(model="m1"), db)
  store = SQLiteIndexStore(uri=db, embedding_dimension=FakeLLM.FAKE_DIM)
  store.upsert_package(
      PackageRecord(package_id="local:mylib",
                    name="mylib",
                    version="v1",
                    language="python",
                    origin_type="local",
                    root_folder_name="mylib"))
  store.upsert_symbol(
      SymbolMetadata(symbol_id="local:mylib|helper",
                     package_id="local:mylib",
                     language="python",
                     kind="function",
                     qualified_name="helper",
                     signature="def helper(x): ...",
                     summary="adds one",
                     parameters_desc={},
                     coordinates=SourceCoordinate(package_id="local:mylib",
                                                  version="v1",
                                                  relative_path="mod_a.py",
                                                  start_line=1,
                                                  end_line=2,
                                                  ast_hash="ast-h")))
  store.put_file("local:mylib", "mod_a.py", "def helper(x):\n    return x + 1\n")
  store.close()
  yaml_path = str(tmp_path / "fetch.yaml")
  json_path = str(tmp_path / "fetch.json")
  fetch_args = ["--log_level", "error", "fetch-source", "local:mylib|helper"]
  assert main(fetch_args + ["--output", json_path]) == 0
  assert main(fetch_args + ["--output", yaml_path]) == 0
  captured = capsys.readouterr()
  assert captured.out == ""
  with open(json_path, encoding="utf-8") as handle:
    expected = json.load(handle)
  with open(yaml_path, encoding="utf-8") as handle:
    text = handle.read()
  assert yaml.safe_load(text) == expected
  assert "source_text: |" in text
  assert "return x + 1" in text


def test_fetch_source_unknown_id_exits_1(tmp_path, monkeypatch, capsys):
  db = str(tmp_path / "index.db")
  _patch_cli(monkeypatch, FakeLLM(model="m1"), db)
  out_path = str(tmp_path / "fetch.json")
  code = main([
      "--log_level", "error", "fetch-source", "local:mylib|nope", "--output", out_path
  ])
  captured = capsys.readouterr()
  assert code == 1
  assert "Unknown symbol_id" in captured.err
  assert not os.path.exists(out_path)


def test_index_rerun_skips_completed_package(tmp_path, monkeypatch):
  """Re-running `index` on an already-indexed library is a no-op.

  The second run must not touch the LLM (no queued responses needed)
  and must not rewrite the package record; a library that was never
  indexed in the same invocation still gets processed.
  """
  roots = str(tmp_path / "A" / "B")
  os.makedirs(roots)
  lib = _make_lib(roots, "resumelib")
  fresh = _make_lib(roots, "freshlib")
  db = str(tmp_path / "index.db")
  transport = FakeLLM(model="m1")
  # First run: one install-spec + summaries for lib. Second run must
  # only need responses for `fresh`.
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))
  for _ in range(8):
    transport.queue("m1", json.dumps(dict(_SUMMARY)))
  _patch_cli(monkeypatch, transport, db, source_roots=[roots])
  assert main(["--log_level", "error", "index", lib]) == 0
  with _open_db(db) as store:
    before = store.get("package", f"local:{lib[len(roots) + 1:]}")
    assert before is not None
  assert main(["--log_level", "error", "index", lib, fresh]) == 0
  # The package record was not rewritten by the skip (same identity,
  # version unchanged proves no second pipeline run for it).
  with _open_db(db) as store:
    after = store.get("package", f"local:{lib[len(roots) + 1:]}")
    assert after == before
    # `fresh` got a real pipeline run: its completion marker exists.
    fresh_record = store.get("package", f"local:{fresh[len(roots) + 1:]}")
    assert store.is_completed(
        f"package:{fresh_record['package_id']}:{fresh_record['version']}")


def test_index_interrupted_package_is_redone_not_skipped(tmp_path, monkeypatch):
  """A package without a completion marker (interrupted run) re-indexes.

  Simulated by writing a package record without `set_completed`, the
  exact state a run stopped mid-package leaves behind.
  """
  from ai_librarian.models import PackageRecord
  roots = str(tmp_path / "A" / "B")
  os.makedirs(roots)
  lib = _make_lib(roots, "halflib")
  db = str(tmp_path / "index.db")
  record = PackageRecord(
      package_id=f"local:{lib[len(roots) + 1:]}",
      name="halflib",
      version="deadbeef",
      language="python",
      origin_type="local",
      repo_url=None,
      root_folder_name="halflib",
  )
  with _open_db(db) as store:
    store.upsert_package(record)
    assert not store.is_completed(f"package:{record.package_id}:deadbeef")
  transport = FakeLLM(model="m1")
  transport.queue("m1", json.dumps(dict(_INSTALL_SPEC)))
  for _ in range(8):
    transport.queue("m1", json.dumps(dict(_SUMMARY)))
  _patch_cli(monkeypatch, transport, db, source_roots=[roots])
  # No skip: the pipeline really runs (transport responses consumed).
  assert main(["--log_level", "error", "index", lib]) == 0
  with _open_db(db) as store:
    assert store.is_completed(
        f"package:{record.package_id}:{store.get('package', record.package_id)['version']}"
    )


def test_mcp_subcommand_serves(monkeypatch, tmp_path):
  import ai_librarian.cli as cli
  import ai_librarian.mcp.server as srv
  db = str(tmp_path / "index.db")
  _patch_cli(monkeypatch, FakeLLM(model="m1"), db)
  served = []

  def fake_serve(config):
    served.append(config)

  monkeypatch.setattr(srv, "serve", fake_serve)
  code = cli.main(["--log_level", "error", "mcp"])
  assert code == 0
  assert len(served) == 1
