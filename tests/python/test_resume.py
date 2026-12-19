"""Tests for the resume helper (public IndexStore API only)."""

from ai_librarian.indexer.resume import completed_version
from ai_librarian.models import PackageRecord
from ai_librarian.storage.sqlite_store import SQLiteIndexStore


def _record(package_id="pkg", version="v1"):
  return PackageRecord(
      package_id=package_id,
      name="pkg",
      version=version,
      language="python",
      origin_type="local",
      repo_url=None,
      root_folder_name="pkg",
  )


def test_completed_version_returns_version_when_marker_set(tmp_path):
  with SQLiteIndexStore(uri=str(tmp_path / "i.db"), embedding_dimension=4) as store:
    store.upsert_package(_record())
    assert completed_version(store, "pkg") is None  # no marker yet
    store.set_completed("package:pkg:v1")
    assert completed_version(store, "pkg") == "v1"


def test_completed_version_none_without_record(tmp_path):
  with SQLiteIndexStore(uri=str(tmp_path / "i.db"), embedding_dimension=4) as store:
    assert completed_version(store, "never-indexed") is None


def test_completed_version_none_for_partial_run(tmp_path):
  """Marker absent but record present = interrupted run -> re-done."""
  with SQLiteIndexStore(uri=str(tmp_path / "i.db"), embedding_dimension=4) as store:
    store.upsert_package(_record(version="v2"))
    store.set_completed("package:pkg:v1")  # stale, wrong version
    assert completed_version(store, "pkg") is None


def test_completed_version_none_for_unknown_id(tmp_path):
  with SQLiteIndexStore(uri=str(tmp_path / "i.db"), embedding_dimension=4) as store:
    assert completed_version(store, None) is None
    assert completed_version(store, "") is None
