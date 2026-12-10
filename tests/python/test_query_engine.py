"""Tests for `search_library` (query/engine.py).

FakeLLM scripts every LLM stage (rewrite, rerank) including failures;
the store is the real SQLite backend seeded via public upserts. Tests
use only the public `SearchEngine.search` API.
"""

import json
import sqlite3

import pytest

from ai_librarian.config.loader import load_config
from ai_librarian.llm.gateway import LLMGateway
from ai_librarian.llm.transport import FakeLLM
from ai_librarian.models import PackageRecord, SourceCoordinate, SymbolMetadata
from ai_librarian.query.engine import SearchEngine, _reciprocal_rank_fusion
from ai_librarian.storage.sqlite_store import SQLiteIndexStore

_SUMMARY = {
    "summary": "s",
    "parameters_desc": {},
    "returns_desc": "r",
    "keywords": ["kw"],
}


def _query_gateway(transport, model="m1"):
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


def _package(package_id="", name="pkg", version="v1", language="python"):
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


def _seed(store, entries):
  """Seed symbols + a package through public upsert APIs."""
  store.upsert_package(_package())
  for entry in entries:
    name = entry["name"]
    store.upsert_symbol(
        _symbol(name,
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


def test_rrf_ranks_intersection_first():
  fused = _reciprocal_rank_fusion([["a", "b", "c"], ["b", "a", "d"]])
  ids = [sid for sid, _ in fused]
  # a and b appear in both lists; a is first in the first list.
  assert ids[0] == "a"
  assert ids[1] == "b"
  # c and d are single-channel; c's channel rank beats d's.
  assert ids[-1] == "d"
  assert "c" in ids


def test_rrf_tie_breaks_stably():
  # Identical channel ranks -> identical scores; ties must break
  # deterministically (first-seen order), not by dict luck.
  fused = _reciprocal_rank_fusion([["x", "y"], ["y", "x"]])
  scores = [s for _, s in fused]
  assert scores[0] == scores[1]
  assert len({s for _, s in fused}) == 1


@pytest.fixture
def store(tmp_path):
  s = SQLiteIndexStore(uri=str(tmp_path / "index.db"),
                       embedding_dimension=FakeLLM.FAKE_DIM)
  yield s
  s.close()


def test_search_without_llm_uses_raw_query_on_both_channels(store):
  _seed(store, [
      {
          "name": "load_parquet",
          "summary": "Load rows from a parquet file.",
          "signature": "def load_parquet(path): ...",
          "keywords": ("parquet", "load"),
      },
  ])
  engine = SearchEngine(store, gateway=None)
  results = engine.search("load parquet rows", "python", rewrite=False)
  assert results, "raw lexical query should hit the seeded summary"
  assert results[0]["qualified_name"] == "load_parquet"
  assert results[0]["package_name"] == "pkg"
  # Agent-lean shape: no source text in results.
  assert "source_text" not in results[0]


def test_search_results_unchanged(store):
  # Regression guard: the fetch-side
  # `package` block must not leak into search hits.
  _seed(store, [
      {
          "name": "load_parquet",
          "summary": "Load rows from a parquet file.",
          "signature": "def load_parquet(path): ...",
          "keywords": ("parquet", "load"),
      },
  ])
  engine = SearchEngine(store, gateway=None)
  results = engine.search("load parquet rows", "python", rewrite=False)
  assert results
  assert set(results[0]) == {
      "symbol_id",
      "qualified_name",
      "language",
      "kind",
      "signature",
      "summary",
      "package_id",
      "package_name",
  }


def test_search_rewrites_via_llm(store):
  transport = FakeLLM(model="m1")
  gateway = _query_gateway(transport)
  _seed(store, [
      {
          "name": "read_table",
          "summary": "Read tabular data into a dataframe.",
          "signature": "def read_table(path): ...",
          "keywords": ("dataframe",),
      },
  ])
  # One scripted rewrite; rerank is skipped (single candidate), so
  # exactly one LLM invocation must happen.
  transport.queue("m1", _rewrite_payload(lexical="read table parquet"))
  engine = SearchEngine(store, gateway)
  results = engine.search("how do I load parquet", "python", rewrite=True, rerank=False)
  assert len(transport.invocations) == 1
  assert results[0]["qualified_name"] == "read_table"


def test_search_rewrite_failure_degrades_to_raw(store):
  transport = FakeLLM(model="m1")
  gateway = _query_gateway(transport)
  _seed(store, [
      {
          "name": "load_parquet",
          "summary": "Load rows from a parquet file.",
          "signature": "def load_parquet(path): ...",
          "keywords": ("parquet",),
      },
  ])
  # Every scripted response fails validation -> GatewayError -> the
  # engine must fall back to the raw query instead of raising.
  for _ in range(3):
    transport.queue("m1", json.dumps({"wrong": "shape"}))
  engine = SearchEngine(store, gateway)
  results = engine.search("load parquet rows", "python", rewrite=True, rerank=False)
  assert results[0]["qualified_name"] == "load_parquet"


def test_search_rerank_reorders_candidates(store):
  transport = FakeLLM(model="m1")
  gateway = _query_gateway(transport)
  _seed(store, [
      {
          "name": "alpha_parse",
          "summary": "Parse text into tokens for the alpha module.",
          "signature": "def alpha_parse(text): ...",
          "keywords": ("parse",),
      },
      {
          "name": "beta_render",
          "summary": "Render parsed tokens to the screen.",
          "signature": "def beta_render(tokens): ...",
          "keywords": ("render",),
      },
      {
          "name": "alpha_cleanup",
          "summary": "Clean up alpha parse leftovers.",
          "signature": "def alpha_cleanup(): ...",
          "keywords": ("parse",),
      },
  ])
  # Fusion puts the two lexical hits above the vector-only hit; the
  # scripted rerank flips the order entirely.
  transport.queue("m1", _rewrite_payload())
  transport.queue(
      "m1",
      json.dumps({"ranking": ["::alpha_cleanup", "::alpha_parse", "::beta_render"]}))
  engine = SearchEngine(store, gateway)
  results = engine.search("parse text", "python", limit=3, rewrite=True, rerank=True)
  assert [r["qualified_name"] for r in results
         ] == ["alpha_cleanup", "alpha_parse", "beta_render"]


def test_search_rerank_failure_keeps_fused_order(store):
  transport = FakeLLM(model="m1")
  gateway = _query_gateway(transport)
  _seed(store, [
      {
          "name": "alpha_parse",
          "summary": "Parse text into tokens for the alpha module.",
          "signature": "def alpha_parse(text): ...",
          "keywords": ("parse",),
      },
      {
          "name": "beta_render",
          "summary": "Render parsed tokens to the screen.",
          "signature": "def beta_render(tokens): ...",
          "keywords": ("render",),
      },
      {
          "name": "alpha_cleanup",
          "summary": "Clean up alpha parse leftovers.",
          "signature": "def alpha_cleanup(): ...",
          "keywords": ("parse",),
      },
  ])
  transport.queue("m1", _rewrite_payload())
  # Every rerank response fails validation -> fused order is kept.
  for _ in range(3):
    transport.queue("m1", json.dumps({"ranking": "not-a-list"}))
  engine = SearchEngine(store, gateway)
  results = engine.search("parse text", "python", limit=3, rewrite=True, rerank=True)
  names = [r["qualified_name"] for r in results]
  assert names != ["alpha_cleanup", "alpha_parse",
                   "beta_render"], "fused order must survive a failed rerank"
  assert set(names) == {"alpha_parse", "beta_render", "alpha_cleanup"}


def test_search_limit_is_respected(store):
  _seed(store, [
      {
          "name": "alpha_parse",
          "summary": "Parse text into tokens for the alpha module.",
          "keywords": ("parse",),
      },
      {
          "name": "beta_render",
          "summary": "Render parsed tokens to the screen.",
          "keywords": ("render",),
      },
      {
          "name": "alpha_cleanup",
          "summary": "Clean up alpha parse leftovers.",
          "keywords": ("parse",),
      },
  ])
  engine = SearchEngine(store, gateway=None)
  results = engine.search("parse render tokens", "python", limit=2, rewrite=False)
  assert len(results) == 2


def test_search_empty_index_is_a_clean_error(store):
  engine = SearchEngine(store, gateway=None)
  with pytest.raises(LookupError, match="index is empty"):
    engine.search("anything", "python")


def test_search_rejects_empty_query(store):
  engine = SearchEngine(store, gateway=None)
  with pytest.raises(ValueError, match="non-empty"):
    engine.search("   ", "python")


def test_search_lexical_failure_degrades_to_vector_channel(tmp_path):
  """R-01: a malformed FTS5 expression must degrade, not crash the search.

  A raising store stub (the public IndexStore seam) simulates
  sqlite3.OperationalError escaping `search_text`; the search must
  survive on the vector channel alone.
  """

  class _BrokenTextStore(SQLiteIndexStore):

    def search_text(self, query, language, limit=10):
      raise sqlite3.OperationalError('fts5: syntax error near "AND ("')

  broken = _BrokenTextStore(uri=str(tmp_path / "index.db"),
                            embedding_dimension=FakeLLM.FAKE_DIM)
  try:
    _seed(broken, [
        {
            "name": "alpha_parse",
            "summary": "Parse text into tokens for the alpha module.",
            "keywords": ("parse",),
        },
    ])
    transport = FakeLLM(model="m1")
    transport.queue("m1", _rewrite_payload(lexical="parses AND (",
                                           semantic="parse text"))
    gateway = _query_gateway(transport)
    engine = SearchEngine(broken, gateway=gateway)
    results = engine.search("parses AND (", "python")
    assert results, "search must degrade to vector-only recall"
    assert results[0]["qualified_name"] == "alpha_parse"
  finally:
    broken.close()


class _ScriptedChannelsStore:
  """Public-seam stub: fixed recall lists + recorded channel limits.

  Mirrors the R-01 stub style — the IndexStore seam the engine is
  allowed to talk to — and records every `search_text`/`search_vector`
  limit it receives plus the sequence of symbol lookups (so the rerank
  pool cut is observable: summaries are fetched before materialize).
  """

  def __init__(self, lexical, vector):
    self._lexical = list(lexical)
    self._vector = list(vector)
    self.channel_limits = []
    self.symbol_gets = []

  def search_text(self, query, language, limit):
    self.channel_limits.append(("text", limit, language))
    return [{"symbol_id": sid, "score": 1.0} for sid in self._lexical]

  def search_vector(self, embedding, language, limit):
    self.channel_limits.append(("vector", limit, language))
    return [{"symbol_id": sid, "score": 1.0} for sid in self._vector]

  def scan(self, kind):
    if kind == "package":
      return iter([{"package_id": "pkg", "name": "pkg"}])
    return iter(())

  def get(self, kind, key):
    if kind == "symbol":
      self.symbol_gets.append(key)
      return {
          "qualified_name": f"q-{key}",
          "language": "python",
          "kind": "function",
          "signature": f"def {key}(): ...",
          "summary": f"summary {key}",
          "package_id": "pkg",
      }
    if kind == "package":
      return {"name": "pkg"}
    return None


def test_search_threads_fetch_k_to_both_channels():
  store = _ScriptedChannelsStore(["a", "b", "c"], ["a", "b", "c"])
  engine = SearchEngine(store, gateway=None, fetch_k=3)
  results = engine.search("anything", "python", rewrite=False, rerank=False)
  # The configured recall width reaches every channel exactly; with no
  # gateway the vector channel is skipped entirely.
  assert store.channel_limits == [("text", 3, "python")]
  assert [r["qualified_name"] for r in results] == ["q-a", "q-b", "q-c"]


def test_search_rerank_pool_cut_reorders_within_pool_only():
  # Four fused candidates [a, b, c, d] (identical channels -> RRF keeps
  # order); the pool is cut to two, so the scripted rerank may only
  # reorder a/b while c/d ride along in fused order.
  store = _ScriptedChannelsStore(["a", "b", "c", "d"], ["a", "b", "c", "d"])
  transport = FakeLLM(model="m1")
  transport.queue("m1", json.dumps({"ranking": ["b", "a"]}))
  gateway = _query_gateway(transport)
  engine = SearchEngine(store, gateway, fetch_k=2, rerank_pool=2)
  results = engine.search("anything", "python", limit=3, rewrite=False, rerank=True)
  assert [r["qualified_name"] for r in results] == ["q-b", "q-a", "q-c"]
  # Pool cut is real: the rerank prompt phase fetched summaries for
  # exactly the first `rerank_pool` fused ids (materialize lookups come
  # after and repeat the reordered head).
  assert store.symbol_gets[:2] == ["a", "b"]
