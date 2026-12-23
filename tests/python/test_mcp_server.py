"""Tests for the MCP stdio server (4.4).

Behavior tests drive the public tool wrappers directly with real
components (real SQLite store, FakeLLM-backed gateway); the stdio
end-to-end test launches the server as a subprocess over line-delimited
JSON-RPC. No `_`-prefixed internals — ours or the SDK's.
"""

import asyncio
import builtins
import json
import os
import subprocess
import sys

import pytest

pytest.importorskip("mcp", reason="mcp extra not installed (pip install -e '.[mcp]')")

from ai_librarian import service
from ai_librarian.config.errors import ConfigError
from ai_librarian.config.loader import load_config
from ai_librarian.llm.gateway import LLMGateway
from ai_librarian.llm.transport import FakeLLM
from ai_librarian.mcp import server as mcp_server
from ai_librarian.models import PackageRecord, SourceCoordinate, SymbolMetadata
from ai_librarian.query.engine import SearchEngine
from ai_librarian.query.fetcher import SourceFetcher
from ai_librarian.storage.sqlite_store import SQLiteIndexStore

_CONFIG_ENV_VAR = "AI_LIBRARIAN_CONFIG"


def _gateway(transport, model="m1"):
  config = load_config(environ={},
                       overrides={
                           "llm": {
                               "indexer_llm": {
                                   "model": model
                               },
                               "query_llm": {
                                   "model": model
                               },
                           }
                       })
  profile = config.llm_profile("query_llm")
  profile.embedding["dimension"] = FakeLLM.FAKE_DIM
  return LLMGateway(profile,
                    transports=[transport],
                    retry_min_wait_s=0.1,
                    retry_max_wait_s=1.0)


def _package(package_id, name, version="v1", language="python"):
  return PackageRecord(package_id=package_id,
                       name=name,
                       version=version,
                       language=language,
                       origin_type="local",
                       root_folder_name=name)


def _symbol(name,
            summary,
            signature="def f(): ...",
            rel_path="mod.py",
            keywords=(),
            language="python"):
  return SymbolMetadata(
      symbol_id=SymbolMetadata.make_symbol_id("", name),
      package_id="",
      language=language,
      kind="function",
      qualified_name=name,
      signature=signature,
      summary=summary,
      parameters_desc={},
      coordinates=SourceCoordinate(package_id="",
                                   version="v1",
                                   relative_path=rel_path,
                                   start_line=1,
                                   end_line=10,
                                   ast_hash=f"ast-{name}"),
  )


def _seed(store, entries, package_id="", name="pkg"):
  """Seed a package + symbols through public upsert APIs."""
  store.upsert_package(_package(package_id, name))
  for entry in entries:
    store.upsert_symbol(
        _symbol(entry["name"],
                entry["summary"],
                signature=entry.get("signature", "def f(): ..."),
                rel_path=entry.get("relative_path", "mod.py"),
                keywords=entry.get("keywords", ())),
        embedding=[0.0] * FakeLLM.FAKE_DIM,
    )


def _rewrite_payload(lexical="load parquet rows",
                     semantic="read tabular files from disk"):
  """Scripted QUERY_REWRITE response."""
  return json.dumps({
      "lexical": lexical,
      "semantic": semantic,
      "keywords": ["parquet"],
  })


def _rerank_payload(ranking):
  """Scripted RERANK response (ids must be full symbol_ids)."""
  return json.dumps({"ranking": ranking})


def _engine(store, fake):
  return SearchEngine(store, gateway=_gateway(fake))


def _fetcher(store):
  return SourceFetcher(store)


def _write(root, relpath, content):
  """Create a real source file on disk (indexing-time fixture)."""
  full = os.path.join(root, *relpath.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(content)


def _fetch_symbol(symbol_id,
                  package_id,
                  relative_path,
                  start_line,
                  end_line,
                  name=None,
                  summary="does the thing"):
  return SymbolMetadata(
      symbol_id=symbol_id,
      package_id=package_id,
      language="python",
      kind="function",
      qualified_name=name or symbol_id.rsplit("|", 1)[-1],
      signature="def f(): ...",
      summary=summary,
      parameters_desc={},
      coordinates=SourceCoordinate(package_id=package_id,
                                   version="v1",
                                   relative_path=relative_path,
                                   start_line=start_line,
                                   end_line=end_line,
                                   ast_hash="ast-x"),
  )


def test_search_library_tool_returns_agent_lean_dicts(tmp_path):
  store = SQLiteIndexStore(uri=str(tmp_path / "idx.db"),
                           embedding_dimension=FakeLLM.FAKE_DIM)
  fake = FakeLLM(model="m1")
  _seed(store, [{
      "name": "load_parquet",
      "summary": "load parquet rows from a file.",
      "keywords": ("parquet",)
  }])
  engine = _engine(store, fake)
  results = mcp_server.search_library_tool(engine,
                                           "load parquet",
                                           "python",
                                           rewrite=False,
                                           rerank=False)
  assert results and results[0]["symbol_id"] == "|load_parquet"
  assert "source_text" not in results[0]
  assert "package_name" in results[0]
  store.close()


def test_search_library_tool_empty_index_maps_to_tool_error(tmp_path):
  from mcp.server.mcpserver.exceptions import ToolError
  store = SQLiteIndexStore(uri=str(tmp_path / "idx.db"),
                           embedding_dimension=FakeLLM.FAKE_DIM)
  fake = FakeLLM(model="m1")
  engine = _engine(store, fake)
  with pytest.raises(ToolError, match="index is empty"):
    mcp_server.search_library_tool(engine,
                                   "anything",
                                   "python",
                                   rewrite=False,
                                   rerank=False)
  store.close()


def test_search_library_tool_empty_query_maps_to_tool_error(tmp_path):
  """A ValueError from the engine (empty query) surfaces as ToolError,
  symmetric with `fetch_symbol_source_tool` (N-13)."""
  from mcp.server.mcpserver.exceptions import ToolError
  store = SQLiteIndexStore(uri=str(tmp_path / "idx.db"),
                           embedding_dimension=FakeLLM.FAKE_DIM)
  fake = FakeLLM(model="m1")
  _seed(store, [{"name": "load_parquet", "summary": "loads parquet"}])
  engine = _engine(store, fake)
  with pytest.raises(ToolError, match="non-empty"):
    mcp_server.search_library_tool(engine, "   ", "python", rewrite=False, rerank=False)
  store.close()


def test_search_library_tool_limit_passthrough(tmp_path):
  store = SQLiteIndexStore(uri=str(tmp_path / "idx.db"),
                           embedding_dimension=FakeLLM.FAKE_DIM)
  fake = FakeLLM(model="m1")
  _seed(store, [{
      "name": "load_parquet",
      "summary": "load parquet rows"
  }, {
      "name": "parse_config",
      "summary": "parse config files"
  }])
  engine = _engine(store, fake)
  results = mcp_server.search_library_tool(engine,
                                           "load parquet",
                                           "python",
                                           limit=1,
                                           rewrite=False,
                                           rerank=False)
  assert len(results) == 1
  store.close()


def test_search_library_tool_runs_llm_pipeline_when_enabled(tmp_path):
  store = SQLiteIndexStore(uri=str(tmp_path / "idx.db"),
                           embedding_dimension=FakeLLM.FAKE_DIM)
  fake = FakeLLM(model="m1")
  _seed(store, [{
      "name": "load_parquet",
      "summary": "load parquet rows"
  }, {
      "name": "parse_config",
      "summary": "parse config files"
  }])
  engine = _engine(store, fake)
  fake.queue("m1", _rewrite_payload())
  fake.queue("m1", _rerank_payload(["|parse_config", "|load_parquet"]))
  results = mcp_server.search_library_tool(engine,
                                           "load parquet",
                                           "python",
                                           rewrite=True,
                                           rerank=True)
  assert results[0]["qualified_name"] == "parse_config"
  store.close()


def test_fetch_symbol_source_tool_reads_stored_text(tmp_path):
  store = SQLiteIndexStore(uri=str(tmp_path / "idx.db"), embedding_dimension=8)
  store.upsert_package(_package("local:mylib", "mylib"))
  store.upsert_symbol(
      _fetch_symbol("local:mylib|compute", "local:mylib", "mod.py", 2, 3))
  store.put_file("local:mylib", "mod.py", "line1\nline2\nline3\nline4\n")
  result = mcp_server.fetch_symbol_source_tool(_fetcher(store), "local:mylib|compute")
  assert result["source_text"] == "line2\nline3\n"
  assert result["source_location"] == "index"
  store.close()


def test_fetch_symbol_source_tool_unknown_id_maps_to_tool_error(tmp_path):
  from mcp.server.mcpserver.exceptions import ToolError
  store = SQLiteIndexStore(uri=str(tmp_path / "idx.db"), embedding_dimension=8)
  fetcher = _fetcher(store)
  with pytest.raises(ToolError, match="Unknown symbol_id"):
    mcp_server.fetch_symbol_source_tool(fetcher, "local:pkg|nope")
  store.close()


def test_fetch_symbol_source_tool_include_internal_deps(tmp_path):
  store = SQLiteIndexStore(uri=str(tmp_path / "idx.db"), embedding_dimension=8)
  store.upsert_package(_package("local:pkg_a", "pkg_a"))
  store.upsert_package(_package("local:pkg_b", "pkg_b"))
  store.put_file("local:pkg_b", "callee.py", "l1\nl2\nl3\n")
  store.upsert_symbol(_fetch_symbol("local:pkg_a|caller",
                                    "local:pkg_a",
                                    "main.py",
                                    1,
                                    2,
                                    name="caller"),
                      dependencies=["local:pkg_a|sibling", "local:pkg_b|callee"])
  store.upsert_symbol(
      _fetch_symbol("local:pkg_a|sibling",
                    "local:pkg_a",
                    "main.py",
                    4,
                    5,
                    name="sibling"))
  store.upsert_symbol(
      _fetch_symbol("local:pkg_b|callee",
                    "local:pkg_b",
                    "callee.py",
                    2,
                    3,
                    name="callee"))
  result = mcp_server.fetch_symbol_source_tool(_fetcher(store),
                                               "local:pkg_a|caller",
                                               include_internal_deps=True)
  assert len(result["internal_deps"]) == 1
  assert result["internal_deps"][0]["symbol_id"] == "local:pkg_b|callee"
  assert result["internal_deps"][0]["source_text"] == "l2\nl3\n"
  store.close()


def test_query_services_returns_pair(tmp_path):
  config = load_config(environ={})
  assert config.source_lookup_paths == []
  engine, fetcher = service.query_services(config, store=None, gateway=None)
  assert engine is not None
  assert fetcher is not None


def test_query_services_builds_working_pair(tmp_path):
  store = SQLiteIndexStore(uri=str(tmp_path / "idx.db"),
                           embedding_dimension=FakeLLM.FAKE_DIM)
  fake = FakeLLM(model="m1")
  _seed(store, [{"name": "load_parquet", "summary": "load parquet rows"}])
  config = load_config(environ={},
                       overrides={"source_lookup_paths": [str(tmp_path / "code")]})
  engine, fetcher = service.query_services(config, store, _gateway(fake))
  results = mcp_server.search_library_tool(engine,
                                           "load parquet",
                                           "python",
                                           rewrite=False,
                                           rerank=False)
  assert results[0]["symbol_id"] == "|load_parquet"
  store.close()

  store = SQLiteIndexStore(uri=str(tmp_path / "idx2.db"), embedding_dimension=8)
  store.upsert_package(_package("local:pkg", "pkg"))
  store.upsert_symbol(
      _fetch_symbol("local:pkg|g", "local:pkg", "mod.py", 1, 1, name="g"))
  store.put_file("local:pkg", "mod.py", "x = 1\n")
  _, fetcher = service.query_services(config, store, None)
  fetched = mcp_server.fetch_symbol_source_tool(fetcher, "local:pkg|g")
  assert fetched["source_text"] == "x = 1\n"
  store.close()


def test_discover_config_honors_env_var(tmp_path):
  cfg = tmp_path / "cfg.toml"
  cfg.write_text('index_store_uri = "sqlite:/tmp/other.db"\n')
  config = service.discover_config(environ={_CONFIG_ENV_VAR: str(cfg)})
  assert config.index_store_uri == "sqlite:/tmp/other.db"
  default = service.discover_config(environ={})
  assert default.index_store_uri == "sqlite://~/.ai_librarian/index.db"


def test_build_server_fails_loudly_without_mcp_extra(monkeypatch):
  # Blocking `mcp` imports simulates the extra being absent; the rest of
  # the package (imported at module top) stays untouched.
  real_import = builtins.__import__

  def blocked(name, globals=None, locals=None, fromlist=(), level=0):
    if name == "mcp" or name.startswith("mcp."):
      raise ImportError(f"No module named {name!r}")
    return real_import(name, globals, locals, fromlist, level)

  monkeypatch.setattr(builtins, "__import__", blocked)
  with pytest.raises(ImportError, match="ai-librarian\\[mcp\\]"):
    mcp_server.build_server(config=load_config(environ={}), store=None, gateway=None)
  # The CLI surface must stay importable without the extra.
  from ai_librarian.cli import main as cli_main
  assert callable(cli_main)


def test_build_server_exposes_exactly_two_tools(tmp_path):
  server = mcp_server.build_server(config=load_config(environ={}),
                                   store=None,
                                   gateway=None)
  tools = asyncio.run(server.list_tools())
  names = [t.name for t in tools]
  assert names == ["search_library", "fetch_symbol_source"]
  schema = {t.name: t.input_schema for t in tools}
  assert set(schema["search_library"]["properties"]) == {
      "query", "language", "limit", "rewrite", "rerank"
  }
  assert set(schema["fetch_symbol_source"]["properties"]) == {
      "symbol_id", "include_internal_deps"
  }


def test_fetch_tool_describes_package_block_precondition(tmp_path):
  server = mcp_server.build_server(config=load_config(environ={}),
                                   store=None,
                                   gateway=None)
  tools = asyncio.run(server.list_tools())
  by_name = {t.name: t for t in tools}
  instructions = server.instructions or ""
  assert "package" in instructions
  assert "precondition to check, not a command to run" in instructions
  description = by_name["fetch_symbol_source"].description or ""
  assert "precondition to check, not a command to run" in description
  assert "manifest" in description
  assert "unverified" in description
  assert "stripped" in description
  assert "provisioning" in description
  assert "null" in description


def test_stdio_smoke_discovers_and_fetches(tmp_path):
  # Seed a package + one symbol with stored text via a parent-process store.
  db_path = tmp_path / "index.db"
  store = SQLiteIndexStore(uri=str(db_path), embedding_dimension=None)
  store.upsert_package(_package("local:pkg", "pkg"))
  store.upsert_symbol(
      _fetch_symbol("local:pkg|g", "local:pkg", "mod.py", 1, 1, name="g"))
  store.put_file("local:pkg", "mod.py", "x = 1\n")
  store.close()

  cfg = tmp_path / "cfg.toml"
  cfg.write_text(f'index_store_uri = "sqlite:{db_path}"\n')
  src_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
  child_env = dict(os.environ)
  child_env["AI_LIBRARIAN_CONFIG"] = str(cfg)
  child_env["PYTHONPATH"] = src_root + os.pathsep + child_env.get("PYTHONPATH", "")
  child_env.pop("AI_LIBRARIAN_INDEX_STORE_URI", None)

  proc = subprocess.Popen([sys.executable, "-m", "ai_librarian.mcp.server"],
                          stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE,
                          text=True,
                          env=child_env,
                          cwd=str(tmp_path))
  try:
    proc.stdin.write(
        json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {
                    "name": "smoke",
                    "version": "0"
                }
            }
        }) + "\n")
    proc.stdin.write(
        json.dumps({
            "jsonrpc": "2.0",
            "method": "notifications/initialized"
        }) + "\n")
    proc.stdin.write(
        json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list"
        }) + "\n")
    proc.stdin.write(
        json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "fetch_symbol_source",
                "arguments": {
                    "symbol_id": "local:pkg|g"
                }
            }
        }) + "\n")
    proc.stdin.flush()

    init_resp = json.loads(proc.stdout.readline())
    tools_resp = json.loads(proc.stdout.readline())
    call_resp = json.loads(proc.stdout.readline())
  finally:
    proc.stdin.close()
    try:
      proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
      proc.kill()
  stderr_text = proc.stderr.read()

  assert "error" not in init_resp, stderr_text
  tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
  assert tool_names == ["search_library", "fetch_symbol_source"], stderr_text
  assert "x = 1" in json.dumps(call_resp), stderr_text


def test_search_library_tool_default_limit_comes_from_shared_constant(tmp_path):
  """The MCP tool's default limit rides the shared config constant.

  With the default limit (10) and only 2 seeded symbols, a bare call
  returns both; an explicit limit=1 returns one — proving the default
  does not clamp results below the store's size.
  """
  store = SQLiteIndexStore(uri=str(tmp_path / "idx.db"),
                           embedding_dimension=FakeLLM.FAKE_DIM)
  fake = FakeLLM(model="m1")
  _seed(store, [{
      "name": "load_parquet",
      "summary": "load parquet rows"
  }, {
      "name": "parse_config",
      "summary": "parse config files"
  }])
  engine = _engine(store, fake)
  both = mcp_server.search_library_tool(engine,
                                        "load parquet",
                                        "python",
                                        rewrite=False,
                                        rerank=False)
  assert len(both) == 2
  one = mcp_server.search_library_tool(engine,
                                       "load parquet",
                                       "python",
                                       limit=1,
                                       rewrite=False,
                                       rerank=False)
  assert len(one) == 1
  store.close()


class _TrackingStore:
  """Minimal store stand-in recording close() calls."""

  def __init__(self, closed):
    self._closed = closed

  def close(self):
    self._closed.append(True)


def _transport_config(tmp_path, mcp_section):
  """Write a TOML config with an optional [mcp] section; return path."""
  cfg = tmp_path / "cfg.toml"
  lines = []
  if mcp_section:
    lines.append("[mcp]")
    lines += [f'{k} = {json.dumps(v)}' for k, v in mcp_section.items()]
  cfg.write_text("\n".join(lines) + "\n")
  return cfg


def test_serve_stdio_is_the_default_contract(tmp_path, monkeypatch):
  config = load_config()
  calls = {}

  class _FakeServer:

    def run(self, **kwargs):
      calls.update(kwargs)
      raise _StopServing()

  closed = []
  monkeypatch.setattr(mcp_server.service, "open_store",
                      lambda config: _TrackingStore(closed))
  monkeypatch.setattr(mcp_server.service, "open_gateway", lambda config: object())
  monkeypatch.setattr(mcp_server, "build_server",
                      lambda config, store, gateway: _FakeServer())
  with pytest.raises(_StopServing):
    mcp_server.serve(config)
  assert calls["transport"] == "stdio"
  assert closed == [True]


def test_serve_http_passes_config_knobs(tmp_path, monkeypatch):
  cfg = _transport_config(
      tmp_path, {
          "transport": "http",
          "host": "127.0.0.1",
          "port": 8901,
          "path": "/mcp",
          "stateless": True
      })
  config = load_config(path=str(cfg))
  calls = {}

  class _FakeServer:

    def run(self, **kwargs):
      calls.update(kwargs)
      raise _StopServing()

  closed = []
  monkeypatch.setattr(mcp_server.service, "open_store",
                      lambda config: _TrackingStore(closed))
  monkeypatch.setattr(mcp_server.service, "open_gateway", lambda config: object())
  monkeypatch.setattr(mcp_server, "build_server",
                      lambda config, store, gateway: _FakeServer())
  with pytest.raises(_StopServing):
    mcp_server.serve(config)
  assert calls["transport"] == "streamable-http"
  assert calls["host"] == "127.0.0.1"
  assert calls["port"] == 8901
  assert calls["streamable_http_path"] == "/mcp"
  assert calls["stateless_http"] is True
  assert closed == [True]


class _StopServing(Exception):
  pass


def test_mcp_transport_flag_overrides_config(tmp_path, monkeypatch):
  """`mcp --transport http` beats a config file saying stdio."""
  import ai_librarian.cli as cli
  cfg = _transport_config(tmp_path, {"transport": "stdio"})
  seen = {}

  def fake_serve(config):
    seen["transport"] = config.mcp["transport"]

  monkeypatch.setattr(cli.service, "open_store", lambda config: _TrackingStore([]))
  monkeypatch.setattr(mcp_server, "serve", fake_serve)
  cli.main(
      ["--log_level", "error", "--config-file",
       str(cfg), "mcp", "--transport", "http"])
  assert seen["transport"] == "http"


def test_mcp_default_transport_comes_from_config(tmp_path, monkeypatch):
  """Without --transport, the config file's mcp.transport wins."""
  import ai_librarian.cli as cli
  cfg = _transport_config(tmp_path, {"transport": "http", "port": 8902})
  seen = {}

  def fake_serve(config):
    seen["transport"] = config.mcp["transport"]
    seen["port"] = config.mcp["port"]

  monkeypatch.setattr(cli.service, "open_store", lambda config: _TrackingStore([]))
  monkeypatch.setattr(mcp_server, "serve", fake_serve)
  cli.main(["--log_level", "error", "--config-file", str(cfg), "mcp"])
  assert seen == {"transport": "http", "port": 8902}


def test_mcp_materialize_rejects_bad_transport(tmp_path):
  cfg = _transport_config(tmp_path, {"transport": "websocket"})
  with pytest.raises(ConfigError, match="mcp.transport"):
    load_config(path=str(cfg))
