"""Tests for the CLI: index + auto-index, cap, failure-tally exit.

All LLM behavior scripted; package fixtures are tmpdir trees located
via configured source roots. Exercises `main(argv)` end to end —
the same entry the console script binds. Store/gateway construction
is swapped for scripted doubles through monkeypatching.
"""

import json
import os

from ai_librarian.cli import main
from ai_librarian.llm.transport import FakeLLM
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
  from ai_librarian.config import load_config as real_load_config

  def fake_open_store(config):
    return SQLiteIndexStore(uri=db_path, embedding_dimension=FakeLLM.FAKE_DIM)

  def fake_open_gateway(config):
    from ai_librarian.llm.gateway import LLMGateway
    profile = config.llm_profile("indexer_llm")
    profile.embedding["dimension"] = FakeLLM.FAKE_DIM
    return LLMGateway(profile, transports=[transport])

  monkeypatch.setattr(cli, "_open_store", fake_open_store)
  monkeypatch.setattr(cli, "_open_gateway", fake_open_gateway)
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


# ---------------------------------------------------------------------------
# index subcommand
# ---------------------------------------------------------------------------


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
  stored = store.get("symbol", "::mod_a.helper")
  assert stored and stored["summary"]
  assert store.kind_size("package") == 1
  store.close()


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


# ---------------------------------------------------------------------------
# auto-index: DAG recursion + cap
# ---------------------------------------------------------------------------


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
  assert store.get("symbol", "::mod_a.use") is not None
  assert store.get("symbol", "::mod_a.helper") is not None
  assert store.kind_size("package") == 2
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
  assert store.get("symbol", "::mod_a.use") is not None
  assert store.get("symbol", "::mod_a.helper") is not None
  store.close()


# ---------------------------------------------------------------------------
# Failure-tally semantics
# ---------------------------------------------------------------------------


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
  assert store.get("symbol", "::mod_a.helper") is not None
  store.close()


def test_config_source_roots_roundtrip():
  from ai_librarian.config import load_config
  config = load_config(environ={}, overrides={"source_lookup_paths": ["/A/B", "/X/Y"]})
  assert config.source_lookup_paths == ["/A/B", "/X/Y"]
