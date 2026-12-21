"""LanceDB backend tests: contract suite + backend-specific cases.

The contract suite runs unchanged against the public IndexStore
surface; the Lance cases below exercise the backend's own guarantees
(dimension pin, FTS convergence, read-your-writes, dispatch).
"""

import shutil

import pytest

pytest.importorskip("lancedb", reason="lancedb wheel not installed")

from ai_librarian.storage.base import (  # noqa: E402, I001
    EmbeddingDimensionError, UnsupportedCapabilityError, open_index_store,
)
from ai_librarian.storage.lance_store import LanceIndexStore  # noqa: E402

from tests.python._storage_contract_suite import (  # noqa: E402, I001
    StorageContractSuite,)

_DATA_DIR = None  # set by the fixture


@pytest.fixture()
def store(tmp_path):
  """One store per test; a fresh Lance dir is cheap (probed)."""
  path = str(tmp_path / "index.lance")
  store = LanceIndexStore(uri=f"lance:{path}",
                          embedding_dimension=StorageContractSuite.DIMENSION)
  try:
    yield store
  finally:
    store.close()
    shutil.rmtree(path, ignore_errors=True)


class TestLanceContract(StorageContractSuite):
  """The backend-agnostic contract suite, Lance edition."""

  pass


# -- backend-specific cases ---------------------------------------------


class TestLanceDimension:
  """The vector column's fixed_size_list width is the physical pin."""

  def test_mismatched_open_is_fatal(self, tmp_path):
    path = str(tmp_path / "idx")
    store = LanceIndexStore(uri=f"lance:{path}", embedding_dimension=4)
    store.close()
    with pytest.raises(EmbeddingDimensionError, match="4"):
      LanceIndexStore(uri=f"lance:{path}", embedding_dimension=8)

  def test_store_only_open_adopts_pinned_width(self, tmp_path):
    path = str(tmp_path / "idx")
    store = LanceIndexStore(uri=f"lance:{path}", embedding_dimension=4)
    store.close()
    reopened = LanceIndexStore(uri=f"lance:{path}")
    assert reopened._tables["symbols"].schema.field("vector").type.list_size \
        == 4  # noqa: SLF001
    reopened.close()

  def test_none_offered_by_new_store_defaults(self, tmp_path):
    path = str(tmp_path / "idx")
    store = LanceIndexStore(uri=f"lance:{path}")
    assert store._tables["symbols"].schema.field("vector").type.list_size \
        == 768  # noqa: SLF001
    store.close()


class TestLanceTransactions:
  """Buffer-backed transaction() is real, not the no-op fallback."""

  def test_commit_on_exit_visible_to_fresh_handle(self, tmp_path):
    path = str(tmp_path / "idx")
    store = LanceIndexStore(uri=f"lance:{path}")
    with store.transaction():
      store.set("package", "tx1", {"v": 1})
    # A *fresh* handle sees only flushed data — proves the commit hit
    # Lance, not just the in-process buffer.
    other = LanceIndexStore(uri=f"lance:{path}")
    try:
      assert other.get("package", "tx1") == {"v": 1}
    finally:
      other.close()
    store.close()

  def test_discard_on_error_leaves_no_trace(self, tmp_path):
    path = str(tmp_path / "idx")
    store = LanceIndexStore(uri=f"lance:{path}")
    with pytest.raises(ValueError):
      with store.transaction():
        store.set("package", "tx2", {"v": 1})
        raise ValueError("Boom")
    assert store.get("package", "tx2") is None
    other = LanceIndexStore(uri=f"lance:{path}")
    try:
      assert other.get("package", "tx2") is None
    finally:
      other.close()
    store.close()

  def test_non_nestable(self, store):
    with pytest.raises(RuntimeError, match="non-nestable"):
      with store.transaction():
        with store.transaction():
          pass


class TestLanceDispatch:
  """URI dispatch and the loud missing-wheel failure."""

  def test_embedded_uri_opens(self, tmp_path):
    path = str(tmp_path / "idx")
    store = open_index_store(f"lance:{path}")
    try:
      store.set("package", "d", {"name": "d"})
      assert store.get("package", "d") == {"name": "d"}
    finally:
      store.close()

  def test_legacy_local_forms_resolve_identically(self, tmp_path):
    path = str(tmp_path / "idx")
    for uri in (f"lance:{path}", f"lance://{path}", f"lance:///{path}"):
      store = open_index_store(uri)
      try:
        assert store._mode == "embedded"  # noqa: SLF001
        store.set("package", "d", {"name": uri})
        assert store.get("package", "d") == {"name": uri}
      finally:
        store.close()

  def test_missing_wheel_is_loud(self, monkeypatch, tmp_path):
    import builtins
    import sys
    real_import = builtins.__import__

    def _no_lancedb(name, *args, **kwargs):
      if name == "lancedb" or name.startswith("lancedb."):
        raise ImportError("No module named 'lancedb'")
      return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_lancedb)
    # Evict any real import from the module cache: the dispatch must
    # re-import (and fail loudly), not find the cached wheel.
    monkeypatch.delitem(sys.modules, "lancedb", raising=False)
    monkeypatch.setattr("ai_librarian.storage.base._STORE_SCHEMES", {})
    monkeypatch.setattr("ai_librarian.storage.base._STORE_SCHEME_ORDER", [])
    with pytest.raises(UnsupportedCapabilityError,
                       match=r"requires the optional lance wheel"):
      open_index_store(f"lance:{tmp_path / 'idx'}")
