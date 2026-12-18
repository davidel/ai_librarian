"""Backend-agnostic IndexStore contract suite.

Every test here runs unchanged against any backend that declares
{TEXT_SEARCH, VECTOR_SEARCH, ATOMIC_MULTI_KEY} and touches only the
public `IndexStore` surface — no `_`-prefixed internals. Concrete
test modules subclass `StorageContractSuite` and provide a `store`
fixture plus capability expectations; today SQLite, tomorrow
Postgres, and any backend after that.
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
)

# Hand-designed 4-dim vectors, embedded into the store's embedding
# space: semantic neighbors must beat non-neighbors under cosine
# distance. The store fixture decides the actual dimension; vectors
# are padded to it via `pad_vec`.
BASE_VECS = {
    "distance_fn": [1.0, 0.1, 0.0, 0.0],
    "distance_fn_v2": [0.9, 0.1, 0.1, 0.0],
    "parser": [0.0, 0.0, 1.0, 0.05],
}


def pad_vec(base, dimension):
  out = [0.0] * dimension
  for i, value in enumerate(base):
    out[i] = value
  return out


def make_symbol(symbol_id,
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


def seed_mixed_languages(store, dimension):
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
  store.upsert_symbol(make_symbol("pydemo::distance_fn",
                                  "distance_fn",
                                  "Computes the distance between two points.",
                                  package_id="pydemo",
                                  language="python"),
                      embedding=pad_vec(BASE_VECS["distance_fn"], dimension))
  store.upsert_symbol(make_symbol("cppdemo::netlab::distance",
                                  "netlab::distance",
                                  "Computes the distance between two points.",
                                  package_id="cppdemo",
                                  language="cpp"),
                      embedding=pad_vec(BASE_VECS["distance_fn"], dimension))
  store.upsert_symbol(make_symbol("cppdemo::netlab::faraway",
                                  "netlab::faraway",
                                  "Unrelated cpp utility.",
                                  package_id="cppdemo",
                                  language="cpp"),
                      embedding=pad_vec(BASE_VECS["parser"], dimension))


def seed_dep_graph(store, dimension):
  """Two packages, three symbols, cross-package edges."""
  for package_id in ("pkg1", "pkg2"):
    store.upsert_package(
        PackageRecord(package_id=package_id,
                      name=package_id,
                      version="1.0",
                      language="python",
                      origin_type="local",
                      root_folder_name=package_id))
  for name in ("a", "b"):
    store.set("filestamp", f"pkg1:{name}.py", {"ast_hash": f"h-{name}"})
  store.set("filestamp", "pkg2:c.py", {"ast_hash": "h-c"})
  store.upsert_symbol(make_symbol("pkg1::a", "a", "a node", package_id="pkg1"),
                      dependencies=["pkg1::b"])
  store.upsert_symbol(make_symbol("pkg1::b", "b", "b node", package_id="pkg1"),
                      dependencies=["pkg2::c"])
  store.upsert_symbol(make_symbol("pkg2::c", "c", "c node", package_id="pkg2"),
                      dependencies=["pkg2::d"])


class StorageContractSuite:
  """Mixin: backend-agnostic tests over the public IndexStore surface."""

  #: backends must support at least these capabilities.
  REQUIRED_CAPABILITIES = frozenset({
      Capability.TEXT_SEARCH,
      Capability.VECTOR_SEARCH,
      Capability.ATOMIC_MULTI_KEY,
  })

  #: embedding dimension the suite's vectors are padded to.
  DIMENSION = 768

  def test_capabilities(self, store):
    missing = self.REQUIRED_CAPABILITIES - set(store.CAPABILITIES)
    assert not missing, f"backend lacks required capabilities: {missing}"

  def test_kv_roundtrip_and_kinds(self, store):
    store.set("package", "demo", {"name": "demo"})
    store.set("symbol", "demo::f", {"summary": "doubles x"})
    assert store.get("package", "demo") == {"name": "demo"}
    assert store.get("symbol", "demo::f") == {"summary": "doubles x"}
    assert store.kind_size("symbol") == 1
    assert sorted(store.scan("package")) == [{"name": "demo"}]
    store.delete("package", "demo")
    assert store.get("package", "demo") is None

  def test_unknown_kind_is_loud(self, store):
    with pytest.raises(KeyError):
      store.get("bogus", "x")

  def test_upsert_symbol_rejects_wrong_embedding_width(self, store):
    """The width check fires a typed boundary error before any row is
    written, naming the offending symbol. Both narrower and wider
    vectors than the store dimension must be rejected."""
    dimension = self.DIMENSION
    store.upsert_symbol(make_symbol("demo::f", "f", "fits the store"),
                        embedding=pad_vec(BASE_VECS["distance_fn"], dimension))
    for width in (4, dimension + 1):
      with pytest.raises(EmbeddingDimensionError) as exc_info:
        store.upsert_symbol(make_symbol(f"demo::bad{width}", f"bad{width}",
                                        "wrong width"),
                            embedding=[0.5] * width)
      message = str(exc_info.value)
      assert f"demo::bad{width}" in message
      assert str(width) in message
      assert str(dimension) in message
      # No partial write: a rejected symbol leaves no rows behind.
      assert store.get("symbol", f"demo::bad{width}") is None
    assert store.kind_size("symbol") == 1

  def test_upsert_symbol_no_embedding_bypasses_width_check(self, store):
    """Structural persists (embedding=None) are always accepted — the
    deferral path relies on writing KV/FTS rows without a vector row."""
    store.upsert_symbol(make_symbol("demo::noemb", "noemb", "no vector"))
    assert store.get("symbol", "demo::noemb") is not None
    assert store.get_symbol("demo::noemb")["summary"] == "no vector"

  def test_text_ranking_prefers_on_topic_symbol(self, store):
    store.upsert_package(
        PackageRecord(package_id="demo",
                      name="demo",
                      version="1.0",
                      language="python",
                      origin_type="local",
                      root_folder_name="demo"))
    store.upsert_symbol(
        make_symbol("demo::spatial.mahalanobis",
                    "spatial.mahalanobis",
                    "Computes the Mahalanobis distance between two vectors.",
                    parameters_desc={
                        "u": "first vector",
                        "v": "second vector"
                    }))
    store.upsert_symbol(
        make_symbol("demo::parse.tokenize", "parse.tokenize",
                    "Splits raw text into tokens for parsing."))
    hits = store.search_text("mahalanobis distance", "python", limit=5)
    assert hits, "expected text-search hits"
    assert hits[0]["symbol_id"] == "demo::spatial.mahalanobis"

  def test_parameter_names_are_not_indexed(self, store):
    symbol = make_symbol("demo::spatial.mahalanobis",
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

  def test_vector_nearest_neighbor_search(self, store):
    dimension = self.DIMENSION
    for symbol_id, base in BASE_VECS.items():
      store.upsert_symbol(make_symbol(f"demo::{symbol_id}", symbol_id,
                                      f"summary {symbol_id}"),
                          embedding=pad_vec(base, dimension))
    hits = store.search_vector(pad_vec(BASE_VECS["distance_fn"], dimension),
                               "python",
                               limit=2)
    assert [h["symbol_id"] for h in hits][0] == "demo::distance_fn"
    assert "demo::parser" not in [h["symbol_id"] for h in hits]

  def test_partial_update_keeps_other_symbols_searchable(self, store):
    dimension = self.DIMENSION
    keep = make_symbol("demo::keep", "keep", "unchanged symbol")
    drop = make_symbol("demo::drop", "drop", "obsolete symbol")
    store.upsert_symbol(keep, embedding=pad_vec(BASE_VECS["distance_fn"], dimension))
    store.upsert_symbol(drop, embedding=pad_vec(BASE_VECS["parser"], dimension))
    # Partial update: rewrite only `drop`'s row set without reindexing
    # the whole package.
    store.upsert_symbol(make_symbol("demo::drop", "drop", "now refactored"),
                        embedding=pad_vec(BASE_VECS["parser"], dimension))
    assert store.get_symbol("demo::drop")["summary"] == "now refactored"
    # The untouched symbol keeps FTS + vec + KV rows.
    hits = store.search_text("unchanged", "python", limit=5)
    assert [h["symbol_id"] for h in hits] == ["demo::keep"]
    vec_hits = store.search_vector(pad_vec(BASE_VECS["distance_fn"], dimension),
                                   "python",
                                   limit=2)
    assert "demo::keep" in [h["symbol_id"] for h in vec_hits]

  def test_dependencies_read_returns_insertion_order(self, store):
    """Public `dependencies()` read for the fetcher's dep attachment."""
    sym = make_symbol("demo::caller", "caller", "calls two things")
    store.upsert_symbol(sym, dependencies=["demo::b", "demo::a"])
    store.upsert_symbol(make_symbol("demo::b", "b", "first callee"))
    store.upsert_symbol(make_symbol("demo::a", "a", "second callee"))
    assert store.dependencies("demo::caller") == ["demo::b", "demo::a"]
    assert store.dependencies("demo::missing") == []

  def test_delete_symbol_removes_every_row(self, store):
    sym = make_symbol("demo::gone", "gone", "to be deleted")
    store.upsert_symbol(sym,
                        dependencies=["demo::other"],
                        embedding=pad_vec(BASE_VECS["distance_fn"], self.DIMENSION),
                        filestamps=[("demo/mod.py", {
                            "ast_hash": "h"
                        })])
    store.delete_symbol("demo::gone")
    assert store.get_symbol("demo::gone") is None
    assert store.search_text("to be deleted", "python") == []
    assert store.search_vector(pad_vec(BASE_VECS["distance_fn"], self.DIMENSION),
                               "python") == []
    assert store.kind_size("symbol") == 0

  def test_search_text_filters_by_language(self, store):
    seed_mixed_languages(store, self.DIMENSION)
    py_hits = store.search_text("distance", "python", limit=5)
    assert [h["symbol_id"] for h in py_hits] == ["pydemo::distance_fn"]
    cpp_hits = store.search_text("distance", "cpp", limit=5)
    assert [h["symbol_id"] for h in cpp_hits] == ["cppdemo::netlab::distance"]
    assert store.search_text("distance", "go", limit=5) == []

  def test_search_vector_filters_by_language(self, store):
    seed_mixed_languages(store, self.DIMENSION)
    query = pad_vec(BASE_VECS["distance_fn"], self.DIMENSION)
    # The python symbol is the nearest neighbour overall; a cpp query
    # must still return the cpp symbol and never the python one.
    cpp_hits = store.search_vector(query, "cpp", limit=1)
    assert [h["symbol_id"] for h in cpp_hits] == ["cppdemo::netlab::distance"]
    py_hits = store.search_vector(query, "python", limit=1)
    assert [h["symbol_id"] for h in py_hits] == ["pydemo::distance_fn"]
    assert store.search_vector(query, "go", limit=1) == []

  def test_delete_symbol_clears_incoming_edges(self, store):
    """Dangling dependency rows must not survive a symbol delete."""
    seed_dep_graph(store, self.DIMENSION)
    store.delete_symbol("pkg1::b")
    assert store.dependencies("pkg1::b") == []
    assert store.dependencies("pkg1::a") == [], "incoming edge a->b must go"

  def test_delete_package_clears_dependency_rows(self, store):
    """Deleting a package must purge its symbols and all edges."""
    seed_dep_graph(store, self.DIMENSION)
    store.delete_package("pkg2")
    assert store.get_symbol("pkg2::c") is None
    assert store.dependencies("pkg2::c") == []
    assert store.dependencies("pkg2::d") == []
    assert store.dependencies("pkg1::b") == [], "cross-package edge b->c must go"
    assert store.kind_size("symbol") == 2  # only pkg1's a and b remain
    assert store.get("symbol", "pkg:pkg2:dep_tree_hash") is None
    assert store.get("symbol", "index:pkg2::c") is None
    assert store.get("filestamp", "pkg2:c.py") is None
    assert store.get("filestamp", "pkg1:a.py") == {"ast_hash": "h-a"}
    assert store.get_package("pkg1") is not None

  def test_put_get_file_roundtrip(self, store):
    store.put_file("pkg", "mod.py", "x = 1\nprint(x)\n")
    assert store.get_file("pkg", "mod.py") == "x = 1\nprint(x)\n"
    assert store.get_file("pkg", "missing.py") is None
    assert store.get_file("other", "mod.py") is None

  def test_put_file_content_addressed_dedup(self, store):
    text = "shared = True\n"
    store.put_file("pkg1", "a.py", text)
    store.put_file("pkg2", "b.py", text)
    store.delete_package_files("pkg1")
    assert store.get_file("pkg1", "a.py") is None
    assert store.get_file("pkg2", "b.py") == text

  def test_delete_package_purges_blobs(self, store):
    seed_dep_graph(store, self.DIMENSION)
    store.put_file("pkg1", "a.py", "a = 1\n")
    store.put_file("pkg1", "only.py", "only = 1\n")
    store.delete_package("pkg1")
    assert store.get_file("pkg1", "a.py") is None
    assert store.get_file("pkg1", "only.py") is None

  def test_delete_package_files_keeps_listed_paths(self, store):
    store.put_file("pkg", "keep.py", "keep\n")
    store.put_file("pkg", "gone.py", "gone\n")
    removed = store.delete_package_files("pkg", keep_paths={"keep.py"})
    assert removed == 1
    assert store.get_file("pkg", "keep.py") == "keep\n"
    assert store.get_file("pkg", "gone.py") is None

  def test_crash_resume_hash_queries_via_filestamps(self, store):
    sym = make_symbol("demo::resume", "resume", "resumable work")
    store.upsert_symbol(sym,
                        filestamps=[("demo/mod.py", {
                            "ast_hash": "h-resume",
                            "mtime": 1
                        })])
    # A resumed indexer re-verifies work: a completed marker plus
    # filestamp lookups answer "is this path already done?".
    store.set_completed("pkg:demo:pass1")
    assert store.is_completed("pkg:demo:pass1")
    assert not store.is_completed("pkg:demo:pass2")
    stamp = store.get("filestamp", "demo/mod.py")
    assert stamp["ast_hash"] == "h-resume"

  def test_transaction_commits_and_rolls_back_atomically(self, store):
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
    # The first transaction's rows survive the rollback of the second.
    assert store.get("package", "tx1") == {"v": 1}

  def test_transaction_is_non_nestable(self, store):
    with store.transaction():
      with pytest.raises(RuntimeError):
        with store.transaction():
          pass

  def test_upsert_package_roundtrip(self, store):
    package = PackageRecord(package_id="my_geometry_lib",
                            name="my_geometry_lib",
                            version="1.0",
                            language="python",
                            origin_type="github",
                            repo_url="https://github.com/org/repo",
                            root_folder_name="C",
                            repo_subpath="libs/math",
                            install_spec=None)
    store.upsert_package(package)
    raw = store.get_package("my_geometry_lib")
    assert raw["repo_subpath"] == "libs/math"
    assert raw["root_folder_name"] == "C"
    assert store.kind_size("package") == 1
