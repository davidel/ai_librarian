"""SQLite storage tests.

Covers BM25 ranking, vector nearest-neighbor search, partial updates
without full index rewrites, crash-resume hash queries, and stored
source files.
"""

import pytest

from ai_librarian.models import (
    PackageRecord,
    SourceCoordinate,
    SymbolMetadata,
)
from ai_librarian.storage.base import (
    Capability,
    EmbeddingDimensionError,
    IndexStore,
    UnsupportedCapabilityError,
    open_index_store,
    parse_index_store_uri,
)
from ai_librarian.storage.sqlite_store import SQLiteIndexStore


# Hand-designed 4-dim vectors, embedded into the store's 768-dim space:
# semantic neighbors must beat non-neighbors under cosine distance.
def _vec(base):
  out = [0.0] * 768
  for i, value in enumerate(base):
    out[i] = value
  return out


VECS = {
    "distance_fn": _vec([1.0, 0.1, 0.0, 0.0]),
    "distance_fn_v2": _vec([0.9, 0.1, 0.1, 0.0]),
    "parser": _vec([0.0, 0.0, 1.0, 0.05]),
}


def _make_symbol(symbol_id,
                 qualified_name,
                 summary,
                 parameters_desc=None,
                 package_id="demo",
                 language="python"):
  return SymbolMetadata(
      symbol_id=symbol_id,
      package_id=package_id,
      language=language,
      kind="function",
      qualified_name=qualified_name,
      signature=f"def {qualified_name}(...): ...",
      summary=summary,
      parameters_desc=parameters_desc or {},
      coordinates=SourceCoordinate(package_id="demo",
                                   version="1.0",
                                   relative_path="demo/mod.py",
                                   start_line=1,
                                   end_line=10,
                                   ast_hash=f"h-{qualified_name}"),
  )


@pytest.fixture
def store(tmp_path):
  store = SQLiteIndexStore(uri=str(tmp_path / "index.db"))
  yield store
  store.close()


def test_capabilities(store):
  assert Capability.TEXT_SEARCH in store.CAPABILITIES
  assert Capability.VECTOR_SEARCH in store.CAPABILITIES
  assert Capability.ATOMIC_MULTI_KEY in store.CAPABILITIES


def test_parse_index_store_uri():
  # `rest` is the raw remainder after the first `:`: network schemes
  # keep their `//authority`, only the sqlite backend strips it.
  cases = [
      ("sqlite:.chatty/scratch/e2e/build/index.db",
       ("sqlite", ".chatty/scratch/e2e/build/index.db")),
      ("sqlite://.chatty/scratch/e2e/build/index.db",
       ("sqlite", "//.chatty/scratch/e2e/build/index.db")),
      ("sqlite:///tmp/abs/index.db", ("sqlite", "///tmp/abs/index.db")),
      ("sqlite:/tmp/abs/index.db", ("sqlite", "/tmp/abs/index.db")),
      ("sqlite://~/.ai_librarian/index.db", ("sqlite", "//~/.ai_librarian/index.db")),
      ("sqlite::memory:", ("sqlite", ":memory:")),
      ("sqlite:", ("sqlite", "")),
      ("rocksdb:/tmp/whatever.db", ("rocksdb", "/tmp/whatever.db")),
      ("mongodb://host:27017/db", ("mongodb", "//host:27017/db")),
      ("mongodb+srv://cluster.example/db", ("mongodb+srv", "//cluster.example/db")),
      ("redis://host:6379/0", ("redis", "//host:6379/0")),
  ]
  for uri, expected in cases:
    assert parse_index_store_uri(uri) == expected
  with pytest.raises(UnsupportedCapabilityError):
    parse_index_store_uri("bare/path.db")


@pytest.mark.parametrize("uri", ["", "bare/path.db"])
def test_open_index_store_no_scheme_is_loud(uri):
  with pytest.raises(UnsupportedCapabilityError):
    open_index_store(uri)


def test_open_index_store_unknown_scheme_is_loud():
  with pytest.raises(UnsupportedCapabilityError):
    open_index_store("rocksdb:/tmp/whatever.db")


def test_open_index_store_sqlite_variants(tmp_path):
  for uri in ("sqlite:%s" % (tmp_path / "a.db"), "sqlite://%s" % (tmp_path / "b.db"),
              "sqlite:%s" % (tmp_path / "c.db")):
    store = open_index_store(uri)
    assert isinstance(store, SQLiteIndexStore)
    store.close()


def test_sqlite_store_strips_scheme_on_direct_construction(tmp_path, monkeypatch):
  """A config-style URI passed straight to the constructor must open
  the same file `open_index_store` would: scheme and `//` stripped,
  never a `sqlite:...` directory on disk."""
  monkeypatch.chdir(tmp_path)
  relative = ".chatty/scratch/e2e/build/index.db"
  for uri in ("sqlite:" + relative, "sqlite://" + relative):
    store = SQLiteIndexStore(uri)
    assert store.path == relative
    assert (tmp_path / relative).is_file()
    assert not (tmp_path / "sqlite:.chatty").exists()
    assert not store.get("package", "missing")
    store.close()
  absolute = "sqlite://%s" % (tmp_path / "abs.db")
  store = SQLiteIndexStore(absolute)
  assert store.path == str(tmp_path / "abs.db")
  store.close()
  store = SQLiteIndexStore("sqlite::memory:")
  assert store.path == ":memory:"
  store.close()
  store = SQLiteIndexStore(":memory:")
  assert store.path == ":memory:"
  store.close()


def test_kv_roundtrip_and_kinds(store):
  store.set("package", "demo", {"name": "demo"})
  store.set("symbol", "demo::f", {"summary": "doubles x"})
  assert store.get("package", "demo") == {"name": "demo"}
  assert store.get("symbol", "demo::f") == {"summary": "doubles x"}
  assert store.kind_size("symbol") == 1
  assert sorted(store.scan("package")) == [{"name": "demo"}]
  store.delete("package", "demo")
  assert store.get("package", "demo") is None


def test_unknown_kind_is_loud(store):
  with pytest.raises(KeyError):
    store.get("bogus", "x")


def test_upsert_symbol_rejects_wrong_embedding_width(store):
  """F-15/N-09: the vec0 width check fires a typed boundary error
  before any row is written, naming the offending symbol. The store
  fixture has no explicit dimension, so it is built at the default
  width (768); both narrower and wider vectors must be rejected."""
  store.upsert_symbol(_make_symbol("demo::f", "f", "fits the store"),
                      embedding=_vec([1.0, 0.0, 0.0, 0.0]))
  for width in (4, 769):
    with pytest.raises(EmbeddingDimensionError) as exc_info:
      store.upsert_symbol(_make_symbol(f"demo::bad{width}", f"bad{width}",
                                       "wrong width"),
                          embedding=[0.5] * width)
    message = str(exc_info.value)
    assert f"demo::bad{width}" in message
    assert str(width) in message
    assert "768" in message
    # No partial write: a rejected symbol leaves no rows behind.
    assert store.get("symbol", f"demo::bad{width}") is None
  assert store.kind_size("symbol") == 1


def test_upsert_symbol_no_embedding_bypasses_width_check(store):
  """Structural persists (embedding=None) are always accepted — the
  deferral path relies on writing KV/FTS rows without a vector row."""
  store.upsert_symbol(_make_symbol("demo::noemb", "noemb", "no vector"))
  assert store.get("symbol", "demo::noemb") is not None
  assert store.get_symbol("demo::noemb")["summary"] == "no vector"


def test_bm25_ranking_prefers_on_topic_symbol(store):
  store.upsert_package(
      PackageRecord(package_id="demo",
                    name="demo",
                    version="1.0",
                    language="python",
                    origin_type="local",
                    root_folder_name="demo"))
  store.upsert_symbol(
      _make_symbol("demo::spatial.mahalanobis",
                   "spatial.mahalanobis",
                   "Computes the Mahalanobis distance between two vectors.",
                   parameters_desc={
                       "u": "first vector",
                       "v": "second vector"
                   }))
  store.upsert_symbol(
      _make_symbol("demo::parse.tokenize", "parse.tokenize",
                   "Splits raw text into tokens for parsing."))
  hits = store.search_text("mahalanobis distance", "python", limit=5)
  assert hits, "expected FTS hits"
  assert hits[0]["symbol_id"] == "demo::spatial.mahalanobis"


def test_parameter_names_are_not_indexed(store):
  symbol = _make_symbol("demo::spatial.mahalanobis",
                        "spatial.mahalanobis",
                        "Mahalanobis distance.",
                        parameters_desc={
                            "u": "first vector",
                            "xyzzy_quantum_parameter": "unused placeholder",
                        })
  store.upsert_symbol(symbol)
  # Searching the *name* of the placeholder parameter must not hit:
  # parameter names are index noise — only descriptions enter.
  hits = store.search_text("xyzzy_quantum_parameter", "python", limit=5)
  assert hits == []


def test_vector_nearest_neighbor_search(store):
  for symbol_id, vec in VECS.items():
    store.upsert_symbol(_make_symbol(f"demo::{symbol_id}", symbol_id,
                                     f"summary {symbol_id}"),
                        embedding=vec)
  hits = store.search_vector(VECS["distance_fn"], "python", limit=2)
  assert [h["symbol_id"] for h in hits][0] == "demo::distance_fn"
  assert "demo::parser" not in [h["symbol_id"] for h in hits]


def test_partial_update_keeps_other_symbols_searchable(store):
  keep = _make_symbol("demo::keep", "keep", "unchanged symbol")
  drop = _make_symbol("demo::drop", "drop", "obsolete symbol")
  store.upsert_symbol(keep, embedding=VECS["distance_fn"])
  store.upsert_symbol(drop, embedding=VECS["parser"])
  # Partial update: rewrite only `drop`'s row set without reindexing
  # the whole package.
  store.upsert_symbol(_make_symbol("demo::drop", "drop", "now refactored"),
                      embedding=VECS["parser"])
  assert store.get_symbol("demo::drop")["summary"] == "now refactored"
  # The untouched symbol keeps FTS + vec + KV rows.
  hits = store.search_text("unchanged", "python", limit=5)
  assert [h["symbol_id"] for h in hits] == ["demo::keep"]
  vec_hits = store.search_vector(VECS["distance_fn"], "python", limit=2)
  assert "demo::keep" in [h["symbol_id"] for h in vec_hits]


def test_dependencies_read_returns_insertion_order(store):
  """Public `dependencies()` read for the fetcher's dep attachment."""
  sym = _make_symbol("demo::caller", "caller", "calls two things")
  store.upsert_symbol(sym, dependencies=["demo::b", "demo::a"])
  store.upsert_symbol(_make_symbol("demo::b", "b", "first callee"))
  store.upsert_symbol(_make_symbol("demo::a", "a", "second callee"))
  assert store.dependencies("demo::caller") == ["demo::b", "demo::a"]
  assert store.dependencies("demo::missing") == []


def test_delete_symbol_removes_every_row(store):
  sym = _make_symbol("demo::gone", "gone", "to be deleted")
  store.upsert_symbol(sym,
                      dependencies=["demo::other"],
                      embedding=VECS["distance_fn"],
                      filestamps=[("demo/mod.py", {
                          "ast_hash": "h"
                      })])
  store.delete_symbol("demo::gone")
  assert store.get_symbol("demo::gone") is None
  assert store.search_text("to be deleted", "python") == []
  assert store.search_vector(VECS["distance_fn"], "python") == []
  assert store.kind_size("symbol") == 0


def _seed_mixed_languages(store):
  """One python + two cpp symbols sharing the token 'distance'."""
  store.upsert_package(
      PackageRecord(package_id="pydemo",
                    name="pydemo",
                    version="1.0",
                    language="python",
                    origin_type="local",
                    root_folder_name="pydemo"))
  store.upsert_package(
      PackageRecord(package_id="cppdemo",
                    name="cppdemo",
                    version="1.0",
                    language="cpp",
                    origin_type="local",
                    root_folder_name="cppdemo"))
  store.upsert_symbol(_make_symbol("pydemo::distance_fn",
                                   "distance_fn",
                                   "Computes the distance between two points.",
                                   package_id="pydemo",
                                   language="python"),
                      embedding=VECS["distance_fn"])
  store.upsert_symbol(_make_symbol("cppdemo::netlab::distance",
                                   "netlab::distance",
                                   "Computes the distance between two points.",
                                   package_id="cppdemo",
                                   language="cpp"),
                      embedding=VECS["distance_fn"])
  store.upsert_symbol(_make_symbol("cppdemo::netlab::faraway",
                                   "netlab::faraway",
                                   "Unrelated cpp utility.",
                                   package_id="cppdemo",
                                   language="cpp"),
                      embedding=VECS["parser"])


def test_search_text_filters_by_language(store):
  _seed_mixed_languages(store)
  py_hits = store.search_text("distance", "python", limit=5)
  assert [h["symbol_id"] for h in py_hits] == ["pydemo::distance_fn"]
  cpp_hits = store.search_text("distance", "cpp", limit=5)
  assert [h["symbol_id"] for h in cpp_hits] == ["cppdemo::netlab::distance"]
  assert store.search_text("distance", "go", limit=5) == []


def test_search_vector_filters_by_language(store):
  _seed_mixed_languages(store)
  # The python symbol is the nearest neighbour overall; a cpp query must
  # still return the cpp symbol (over-fetch past the foreign hit) and
  # never the python one.
  cpp_hits = store.search_vector(VECS["distance_fn"], "cpp", limit=1)
  assert [h["symbol_id"] for h in cpp_hits] == ["cppdemo::netlab::distance"]
  py_hits = store.search_vector(VECS["distance_fn"], "python", limit=1)
  assert [h["symbol_id"] for h in py_hits] == ["pydemo::distance_fn"]
  assert store.search_vector(VECS["distance_fn"], "go", limit=1) == []


def _seed_dep_graph(store):
  """pkg1: a -> b; pkg1: b -> c; pkg2: c -> d (cross-package edge)."""
  store.upsert_package(
      PackageRecord(package_id="pkg1",
                    name="pkg1",
                    version="1.0",
                    language="python",
                    origin_type="local",
                    root_folder_name="pkg1"))
  store.upsert_package(
      PackageRecord(package_id="pkg2",
                    name="pkg2",
                    version="1.0",
                    language="python",
                    origin_type="local",
                    root_folder_name="pkg2"))
  for package_id, name in (("pkg1", "a"), ("pkg1", "b"), ("pkg2", "c"), ("pkg2", "d")):
    store.upsert_symbol(_make_symbol(f"{package_id}::{name}",
                                     name,
                                     f"{name} node",
                                     package_id=package_id),
                        embedding=_vec([0.1, 0.0, 0.0, 0.0]),
                        filestamps=[(f"{package_id}:{name}.py", {
                            "ast_hash": f"h-{name}"
                        })])
  store.upsert_symbol(_make_symbol("pkg1::a", "a", "a node", package_id="pkg1"),
                      dependencies=["pkg1::b"])
  store.upsert_symbol(_make_symbol("pkg1::b", "b", "b node", package_id="pkg1"),
                      dependencies=["pkg2::c"])
  store.upsert_symbol(_make_symbol("pkg2::c", "c", "c node", package_id="pkg2"),
                      dependencies=["pkg2::d"])


def test_delete_symbol_clears_incoming_edges(store):
  """R-02: dangling dependency rows must not survive a symbol delete."""
  _seed_dep_graph(store)
  store.delete_symbol("pkg1::b")
  assert store.dependencies("pkg1::b") == []
  assert store.dependencies("pkg1::a") == [], "incoming edge a->b must go"


def test_delete_package_clears_dependency_rows(store):
  """R-02: deleting a package must purge its symbols and all edges."""
  _seed_dep_graph(store)
  store.delete_package("pkg2")
  assert store.get_package("pkg2") is None
  assert store.get_symbol("pkg2::c") is None
  assert store.get_symbol("pkg2::d") is None
  assert store.dependencies("pkg2::c") == []
  assert store.dependencies("pkg2::d") == []
  assert store.dependencies("pkg1::b") == [], "cross-package edge b->c must go"
  assert store.kind_size("symbol") == 2  # only pkg1's a and b remain
  assert store.get("symbol", "pkg:pkg2:dep_tree_hash") is None
  assert store.get("symbol", "index:pkg2::c") is None
  assert store.get("filestamp", "pkg2:c.py") is None
  assert store.get("filestamp", "pkg1:a.py") == {"ast_hash": "h-a"}
  assert store.get_package("pkg1") is not None


def test_put_get_file_roundtrip(store):
  store.put_file("pkg", "mod.py", "x = 1\nprint(x)\n")
  assert store.get_file("pkg", "mod.py") == "x = 1\nprint(x)\n"
  assert store.get_file("pkg", "missing.py") is None
  assert store.get_file("other", "mod.py") is None


def test_put_file_content_addressed_dedup(store):
  text = "shared = True\n"
  store.put_file("pkg1", "a.py", text)
  store.put_file("pkg2", "b.py", text)
  store.delete_package_files("pkg1")
  assert store.get_file("pkg1", "a.py") is None
  assert store.get_file("pkg2", "b.py") == text


def test_delete_package_purges_blobs(store):
  _seed_dep_graph(store)
  store.put_file("pkg1", "a.py", "a = 1\n")
  store.put_file("pkg1", "only.py", "only = 1\n")
  store.delete_package("pkg1")
  assert store.get_file("pkg1", "a.py") is None
  assert store.get_file("pkg1", "only.py") is None


def test_delete_package_files_keeps_listed_paths(store):
  store.put_file("pkg", "keep.py", "keep\n")
  store.put_file("pkg", "gone.py", "gone\n")
  removed = store.delete_package_files("pkg", keep_paths={"keep.py"})
  assert removed == 1
  assert store.get_file("pkg", "keep.py") == "keep\n"
  assert store.get_file("pkg", "gone.py") is None


def test_base_store_file_methods_are_not_implemented():
  store = IndexStore()
  with pytest.raises(NotImplementedError):
    store.get_file("pkg", "mod.py")
  with pytest.raises(NotImplementedError):
    store.put_file("pkg", "mod.py", "x = 1\n")
  with pytest.raises(NotImplementedError):
    store.delete_package_files("pkg")


def test_crash_resume_hash_queries_via_filestamps(store):
  sym = _make_symbol("demo::resume", "resume", "resumable work")
  store.upsert_symbol(sym,
                      filestamps=[("demo/mod.py", {
                          "ast_hash": "h-resume",
                          "mtime": 1
                      })])
  # Simulate a resumed indexer re-verifying work: a completed marker
  # plus filestamp lookups answer "is this path already done?".
  store.set_completed("pkg:demo:pass1")
  assert store.is_completed("pkg:demo:pass1")
  assert not store.is_completed("pkg:demo:pass2")
  stamp = store.get("filestamp", "demo/mod.py")
  assert stamp["ast_hash"] == "h-resume"


def test_transaction_commits_and_rolls_back_atomically(store):
  with store.transaction():
    store.set("package", "tx1", {"v": 1})
    store.set("symbol", "demo::tx", {"v": 1})
  assert store.get("package", "tx1") == {"v": 1}
  assert store.get("symbol", "demo::tx") == {"v": 1}
  with pytest.raises(ValueError):
    with store.transaction():
      store.set("package", "tx2", {"v": 1})
      store.set("symbol", "demo::tx2", {"v": 1})
      raise ValueError("Boom")
  assert store.get("package", "tx2") is None
  assert store.get("symbol", "demo::tx2") is None


def test_transaction_is_non_nestable(store):
  with store.transaction():
    with pytest.raises(RuntimeError):
      with store.transaction():
        pass


def test_upsert_package_roundtrip(store):
  spec = None
  package = PackageRecord(package_id="my_geometry_lib",
                          name="my_geometry_lib",
                          version="1.0",
                          language="python",
                          origin_type="github",
                          repo_url="https://github.com/org/repo",
                          root_folder_name="C",
                          repo_subpath="libs/math",
                          install_spec=spec)
  store.upsert_package(package)
  raw = store.get_package("my_geometry_lib")
  assert raw["repo_subpath"] == "libs/math"
  assert raw["root_folder_name"] == "C"
  assert store.kind_size("package") == 1
