"""Pinned-config record tests.

The store pins its embedding model and dimension in one config record
so every indexing run opening the store must agree on what built the
vectors. A disagreeing open is refused at open time; a field never
supplied stays unpinned and adopts the first real value offered.
"""

import sqlite3

import pytest
import sqlite_vec

from ai_librarian.storage.base import EmbeddingDimensionError
from ai_librarian.storage.sqlite_store import SQLiteIndexStore


def test_fresh_store_pins_dimension_and_model(tmp_path):
  store = SQLiteIndexStore(str(tmp_path / "index.db"),
                           embedding_dimension=4,
                           embedding_model="embed-a")
  pinned = store.get_pinned_config()
  store.close()
  assert pinned == {
      "version": 2,
      "embedding_model": "embed-a",
      "embedding_dimension": 4,
  }


def test_reopen_with_same_facts_opens(tmp_path):
  path = str(tmp_path / "index.db")
  store = SQLiteIndexStore(path, embedding_dimension=4, embedding_model="embed-a")
  store.close()
  reopened = SQLiteIndexStore(path, embedding_dimension=4, embedding_model="embed-a")
  reopened.close()


def test_reopen_with_different_dimension_refused(tmp_path):
  path = str(tmp_path / "index.db")
  store = SQLiteIndexStore(path, embedding_dimension=4, embedding_model="embed-a")
  store.close()
  with pytest.raises(EmbeddingDimensionError) as exc_info:
    SQLiteIndexStore(path, embedding_dimension=8, embedding_model="embed-a")
  message = str(exc_info.value)
  assert "embedding_dimension=4" in message
  assert "embedding_dimension" in message
  assert "8" in message


def test_reopen_with_different_model_refused(tmp_path):
  path = str(tmp_path / "index.db")
  store = SQLiteIndexStore(path, embedding_dimension=4, embedding_model="embed-a")
  store.close()
  with pytest.raises(EmbeddingDimensionError) as exc_info:
    SQLiteIndexStore(path, embedding_dimension=4, embedding_model="embed-b")
  assert "embed-a" in str(exc_info.value)
  assert "embed-b" in str(exc_info.value)


def test_store_only_open_adopts_pinned_dimension(tmp_path):
  path = str(tmp_path / "index.db")
  store = SQLiteIndexStore(path, embedding_dimension=4, embedding_model="embed-a")
  store.close()
  reopened = SQLiteIndexStore(path)
  pinned = reopened.get_pinned_config()
  reopened.close()
  assert pinned["embedding_dimension"] == 4
  assert pinned["embedding_model"] == "embed-a"


def test_null_model_adopts_and_pins_on_later_open(tmp_path):
  path = str(tmp_path / "index.db")
  store = SQLiteIndexStore(path, embedding_dimension=4)
  assert store.get_pinned_config()["embedding_model"] is None
  store.close()
  upgraded = SQLiteIndexStore(path, embedding_dimension=4, embedding_model="embed-a")
  pinned = upgraded.get_pinned_config()
  upgraded.close()
  assert pinned["embedding_model"] == "embed-a"
  with pytest.raises(EmbeddingDimensionError):
    SQLiteIndexStore(path, embedding_dimension=4, embedding_model="embed-b")


def _write_legacy_store(path, dimension):
  """Hand-build a pre-pinning store file: vec0 table, no config record."""
  conn = sqlite3.connect(str(path))
  if hasattr(conn, "enable_load_extension"):
    conn.enable_load_extension(True)
  sqlite_vec.load(conn)
  conn.execute("CREATE VIRTUAL TABLE symbols_vec USING vec0("
               f"symbol_id TEXT PRIMARY KEY, embedding FLOAT[{dimension}])")
  conn.commit()
  conn.close()


def test_legacy_store_backfills_dimension_and_verifies(tmp_path):
  path = tmp_path / "index.db"
  _write_legacy_store(path, 4)
  store = SQLiteIndexStore(str(path), embedding_dimension=4, embedding_model="embed-a")
  pinned = store.get_pinned_config()
  store.close()
  assert pinned["embedding_dimension"] == 4
  assert pinned["embedding_model"] == "embed-a"


def test_outdated_pinned_config_version_refused(tmp_path):
  """A version-1 record (old symbol_id format) refuses the open with
  a delete-and-reindex diagnostic instead of silently upgrading."""
  path = str(tmp_path / "index.db")
  store = SQLiteIndexStore(path, embedding_dimension=4, embedding_model="embed-a")
  store.close()
  conn = sqlite3.connect(path)
  row = conn.execute("SELECT value FROM meta WHERE key = 'pinned_config'").fetchone()
  record = row[0].replace('"version": 2', '"version": 1')
  assert record != row[0]
  conn.execute("UPDATE meta SET value = ? WHERE key = 'pinned_config'", (record,))
  conn.commit()
  conn.close()
  with pytest.raises(EmbeddingDimensionError) as exc_info:
    SQLiteIndexStore(path, embedding_dimension=4, embedding_model="embed-a")
  message = str(exc_info.value)
  assert "version 1" in message
  assert "Delete the index store and reindex" in message


def test_legacy_store_with_wrong_dimension_refused(tmp_path):
  path = tmp_path / "index.db"
  _write_legacy_store(path, 4)
  with pytest.raises(EmbeddingDimensionError):
    SQLiteIndexStore(str(path), embedding_dimension=8)
