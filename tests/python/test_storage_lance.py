"""LanceDB backend tests: contract suite + backend-specific cases.

The contract suite runs unchanged against the public IndexStore
surface; the Lance cases below exercise the backend's own guarantees
(dimension pin, FTS convergence, read-your-writes, dispatch).
"""

import shutil

import pytest

pytest.importorskip("lancedb", reason="lancedb wheel not installed")

from ai_librarian.storage.base import (  # noqa: E402, I001
    EmbeddingDimensionError, open_index_store,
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


class TestLanceOverlayReads:
  """Reads overlay the staging buffer instead of flushing it.

  Regression: `_read_barrier` used to commit the buffer on every read,
  so the read-heavy summarize stage forced a Lance commit per get() —
  thousands of manifests/transaction files per run and flush thresholds
  that never fired."""

  @staticmethod
  def _manifest_count(store, table):
    import os
    versions = os.path.join(store._target, f"{table}.lance", "_versions")
    return len(os.listdir(versions))

  def test_read_never_commits(self, store):
    store.set("package", "p1", {"v": 1})
    store.set("package", "p2", {"v": 2})
    before = self._manifest_count(store, "kv")
    assert store.get("package", "p1") == {"v": 1}
    assert store.get("package", "missing") is None
    assert list(store.scan("package"))
    assert store.kind_size("package") >= 1
    assert self._manifest_count(store, "kv") == before

  def test_read_your_writes_via_overlay(self, store):
    store.set("symbol", "s1", {"summary": "one"})
    # Staged value visible without any commit having happened.
    assert store.get("symbol", "s1") == {"summary": "one"}
    assert {"summary": "one"} in list(store.scan("symbol"))
    # Tombstone hides the staged row too.
    store.delete("symbol", "s1")
    assert store.get("symbol", "s1") is None
    assert all(r.get("summary") != "one" for r in store.scan("symbol"))

  def test_tombstone_hides_committed_row(self, store):
    store.set("package", "p1", {"v": 1})
    store.close()
    store = LanceIndexStore(uri=store.uri,
                            embedding_dimension=StorageContractSuite.DIMENSION)
    assert store.get("package", "p1") == {"v": 1}
    store.delete("package", "p1")
    assert store.get("package", "p1") is None
    assert list(store.scan("package")) == []
    assert store.kind_size("package") == 0
    store.close()

  def test_staged_overrides_committed(self, store):
    store.set("package", "p1", {"v": 1})
    store.close()
    store = LanceIndexStore(uri=store.uri,
                            embedding_dimension=StorageContractSuite.DIMENSION)
    assert store.get("package", "p1") == {"v": 1}
    store.set("package", "p1", {"v": 2})
    assert store.get("package", "p1") == {"v": 2}
    assert [r["v"] for r in store.scan("package")] == [2]
    store.close()

  def test_staged_file_visible_without_commit(self, store):
    store.put_file("pkg", "a.py", "print(1)")
    assert store.get_file("pkg", "a.py") == "print(1)"
    store.delete_package_files("pkg")
    assert store.get_file("pkg", "a.py") is None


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
    # Evict any real import from the module cache: the constructor must
    # re-import (and fail loudly), not find the cached wheel.
    monkeypatch.delitem(sys.modules, "lancedb", raising=False)
    # Discovery succeeded (the module imports fine without the wheel);
    # the failure is a natural ImportError from the constructor.
    with pytest.raises(ImportError, match="No module named 'lancedb'"):
      open_index_store(f"lance:{tmp_path / 'idx'}")
