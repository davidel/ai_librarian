"""Focused tests for pipeline stage seams (public entry points only).

Each test drives a stage through its constructor + `run()` seam with
fabricated inputs, so the stage contracts from the pipeline refactor
are exercised independently of the full `IndexPipeline` integration
tests in `test_indexer_pipeline.py`. No underscore-prefixed internals
are touched.
"""

import os

from ai_librarian.indexer.bookkeeping_stage import BookkeepingStage
from ai_librarian.indexer.gc_stage import GCStage
from ai_librarian.indexer.graph import SymbolGraph
from ai_librarian.indexer.graph_stage import GraphStage
from ai_librarian.indexer.parse_stage import ParseStage
from ai_librarian.indexer.run_state import RunState
from ai_librarian.indexer.websearch_stage import WebSearchStage
from ai_librarian.models import (
    CallEdge,
    ExtractedSymbol,
    ModuleImports,
    PackageRecord,
)
from ai_librarian.parsing.base import ParseResult
from ai_librarian.storage.base import IndexStore
from ai_librarian.storage.sqlite_store import SQLiteIndexStore

_EMPTY_IMPORTS = ModuleImports.build(imports={})


def _package(package_id="local:pkg", name="pkg", language="python", version="v1"):
  return PackageRecord(
      package_id=package_id,
      name=name,
      version=version,
      language=language,
      origin_type="local",
      root_folder_name=name,
  )


def _symbol(qualified_name, calls=()):
  return ExtractedSymbol(
      symbol_id=f"local:pkg|{qualified_name}",
      kind="function",
      qualified_name=qualified_name,
      signature=f"def {qualified_name}():",
      relative_path="mod.py",
      start_line=1,
      end_line=3,
      ast_hash=f"hash-{qualified_name}",
      calls=calls,
  )


def test_graph_stage_returns_graph_from_parse_results():
  parse_results = {
      "mod.py":
          ParseResult(symbols=[_symbol("a"), _symbol("b")],
                      module_imports=_EMPTY_IMPORTS),
      "other.py":
          ParseResult(symbols=[_symbol("c")], module_imports=_EMPTY_IMPORTS),
  }
  graph = GraphStage(_package()).run(parse_results)
  assert set(graph.symbols) == {
      "local:pkg|a",
      "local:pkg|b",
      "local:pkg|c",
  }


def _adapter_symbol(qualified_name, kind="function", parent=None, calls=()):
  """Adapter-shaped symbol: empty-package ``|name`` id, as emitted
  before the graph stage rebinds it to the owning package."""
  return ExtractedSymbol(
      symbol_id=ExtractedSymbol.make_symbol_id("", qualified_name),
      kind=kind,
      qualified_name=qualified_name,
      signature=f"def {qualified_name}():",
      relative_path="mod.py",
      start_line=1,
      end_line=3,
      ast_hash=f"hash-{qualified_name}",
      parent_symbol_id=(ExtractedSymbol.make_symbol_id("", parent) if parent else None),
      calls=tuple(calls),
  )


def test_graph_stage_resolves_self_calls_after_package_rebind():
  # Regression: member resolution synthesized empty-package ids
  # (|mod.A.helper), which never matched the rebound graph, so every
  # self-call edge was dropped (e2e sqlalchemy/httpx edge loss).
  graph = GraphStage(_package()).run({
      "mod.py":
          ParseResult(
              symbols=[
                  _adapter_symbol("mod.A", kind="class"),
                  _adapter_symbol(
                      "mod.A.run",
                      kind="method",
                      parent="mod.A",
                      calls=(CallEdge(receiver="self",
                                      callee_name="helper",
                                      call_kind="self"),),
                  ),
                  _adapter_symbol("mod.A.helper", kind="method", parent="mod.A"),
              ],
              module_imports=_EMPTY_IMPORTS,
          )
  })
  assert ("local:pkg|mod.A.run", "local:pkg|mod.A.helper") in set(graph.edges())


def test_graph_stage_resolves_class_receiver_calls_after_package_rebind():
  graph = GraphStage(_package()).run({
      "mod.py":
          ParseResult(
              symbols=[
                  _adapter_symbol("mod.A", kind="class"),
                  _adapter_symbol("mod.A.build", kind="method", parent="mod.A"),
                  _adapter_symbol(
                      "mod.make",
                      calls=(CallEdge(receiver="A",
                                      callee_name="build",
                                      call_kind="attribute"),),
                  ),
              ],
              module_imports=_EMPTY_IMPORTS,
          )
  })
  assert ("local:pkg|mod.make", "local:pkg|mod.A.build") in set(graph.edges())


class _NullDeferred:

  def prune(self, current):
    self.current = current


def test_parse_stage_stores_source_and_gc_reconciles_vanished_files(tmp_path):
  workspace = tmp_path / "pkg"
  workspace.mkdir()
  (workspace / "keep.py").write_text("def keep():\n  return 1\n")
  (workspace / "gone.py").write_text("def gone():\n  return 2\n")
  (workspace / "pyproject.toml").write_text('[project]\nname = "pkg"\n')
  store = SQLiteIndexStore(str(tmp_path / "index.db"), embedding_dimension=4)
  package = _package()
  try:
    stage = ParseStage(package, str(workspace), store)
    state = RunState()
    stage.run(state)
    assert store.get_file("local:pkg", "keep.py") == "def keep():\n  return 1\n"
    assert store.get_file("local:pkg", "gone.py") == "def gone():\n  return 2\n"
    assert "pyproject.toml" in state.parse.present_files
    assert "keep.py" in state.parse.present_files

    store.put_file("local:pkg", "pyproject.toml", '[project]\nname = "pkg"\n')
    os.remove(workspace / "gone.py")
    state2 = RunState()
    stage.run(state2)
    assert "gone.py" not in state2.parse.present_files

    gc = GCStage(store, package, _NullDeferred())
    gc.run(SymbolGraph(), present_paths=state2.parse.present_files)
    assert store.get_file("local:pkg", "gone.py") is None
    assert store.get_file("local:pkg", "keep.py") == "def keep():\n  return 1\n"
    assert store.get_file("local:pkg", "pyproject.toml") == '[project]\nname = "pkg"\n'
  finally:
    store.close()


class _RecordingStore:
  """Fake index store recording bookkeeping write order."""

  def __init__(self):
    self.events = []
    self.records = {}

  # Key builders come from the shared IndexStore base; a recording
  # store must expose the same wire-format vocabulary.
  side_record_key = IndexStore.side_record_key
  dep_tree_key = IndexStore.dep_tree_key
  imports_key = IndexStore.imports_key
  websearch_findings_key = IndexStore.websearch_findings_key
  deferred_key = IndexStore.deferred_key

  def upsert_package(self, package):
    self.events.append(("upsert_package", package.package_id))

  def set(self, kind, key, value):
    self.events.append(("set", kind, key))
    self.records[key] = value

  def set_completed(self, key):
    self.events.append(("set_completed", key))


class _RecordingDeferred:

  def persist(self):
    self.persisted = True


def test_bookkeeping_stage_persists_in_order_and_returns_none():
  store = _RecordingStore()
  deferred = _RecordingDeferred()
  package = _package()
  stage = BookkeepingStage(store, package, deferred)
  result = stage.run({"requests": ("KNOWN", "requests")}, "hash123")
  assert result is None
  assert deferred.persisted is True
  assert [event[0] for event in store.events] == [
      "upsert_package",
      "set",
      "set",
      "set_completed",
  ]
  assert store.records["pkg:local:pkg:dep_tree_hash"] == {"hash": "hash123"}
  assert store.records["pkg:local:pkg:imports"] == {"requests": ["KNOWN", "requests"]}
  assert store.events[-1] == ("set_completed", "package:local:pkg:v1")


class _SeededStore:
  """Fake store holding a persisted websearch-findings side record."""

  websearch_findings_key = IndexStore.websearch_findings_key

  def __init__(self, findings):
    self._findings = findings
    self.writes = {}

  def get(self, kind, key):
    if key.endswith(":websearch_findings"):
      return dict(self._findings)
    return self.writes.get(key)

  def set(self, kind, key, value):
    self.writes[key] = value


def test_websearch_stage_seeds_only_bare_root_findings():
  store = _SeededStore({
      "requests": {
          "summary": "bare root digest"
      },
      "requests|get": {
          "summary": "per-api digest"
      },
  })
  stage = WebSearchStage(_package(), store, gateway=None)
  state = RunState()
  stage.run(state)
  assert state.websearch.websearch_findings == {
      "requests": {
          "summary": "bare root digest"
      }
  }
