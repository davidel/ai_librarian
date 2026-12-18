"""SQLite storage tests.

Backend-agnostic contract coverage lives in
`_storage_contract_suite.StorageContractSuite`; this module runs it
against SQLiteIndexStore and keeps the SQLite-specific tests: URI
parsing, `open_index_store` dispatch, and direct-construction path
handling.
"""

import pytest

from ai_librarian.storage.base import (
    IndexStore,
    UnsupportedCapabilityError,
    open_index_store,
    parse_index_store_uri,
)
from ai_librarian.storage.sqlite_store import SQLiteIndexStore
from tests.python._storage_contract_suite import StorageContractSuite


class TestSQLiteStorage(StorageContractSuite):

  @pytest.fixture
  def store(self, tmp_path):
    store = SQLiteIndexStore(uri=str(tmp_path / "index.db"))
    yield store
    store.close()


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


def test_sqlite_store_strips_scheme_on_direct_construction(tmp_path):
  """A config-style URI passed straight to the constructor must open
  the same file `open_index_store` would: scheme and `//` stripped,
  never a `sqlite:...` directory on disk."""
  relative = ".chatty/scratch/e2e/build/index.db"
  for uri in ("sqlite:" + relative, "sqlite://" + relative):
    store = SQLiteIndexStore(uri)
    assert store.path == relative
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


def test_base_store_file_methods_are_not_implemented():
  store = IndexStore()
  with pytest.raises(NotImplementedError):
    store.get_file("pkg", "mod.py")
  with pytest.raises(NotImplementedError):
    store.put_file("pkg", "mod.py", "x = 1\n")
  with pytest.raises(NotImplementedError):
    store.delete_package_files("pkg")
