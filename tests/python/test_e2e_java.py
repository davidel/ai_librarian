"""End-to-end Java indexing: ParseStage over a real JDK-backed parse.

Drives the real stage surface against the golden Java fixtures: real
workspace on disk, real SQLiteIndexStore, real ParseStage dispatch
(which spawns the worker, which spawns the JVM extractor). JDK-gated
like the adapter tests. Mirrors
``test_parse_stage_stores_source_and_gc_reconciles_vanished_files``
from test_pipeline_stages.py for the store surface.
"""

import os
import shutil

import pytest

pytestmark = pytest.mark.skipif(shutil.which("javac") is None,
                                reason="JDK (javac) not available")


def _package():
  from ai_librarian.models import PackageRecord
  return PackageRecord(
      package_id="local:inv",
      name="inv",
      version="v1",
      language="java",
      origin_type="local",
      root_folder_name="inv",
  )


def _copy_fixtures(workspace):
  import os
  src = os.path.join(os.path.dirname(__file__), "fixtures", "java")
  for name in os.listdir(src):
    shutil.copy(os.path.join(src, name), workspace / name)


def test_parse_stage_full_pipeline(tmp_path):
  """One ParseStage run indexes the Java fixtures end to end."""
  from ai_librarian.indexer.parse_stage import ParseStage
  from ai_librarian.indexer.run_state import RunState
  from ai_librarian.storage.sqlite_store import SQLiteIndexStore

  workspace = tmp_path / "inv"
  workspace.mkdir()
  _copy_fixtures(workspace)
  store = SQLiteIndexStore(str(tmp_path / "index.db"), embedding_dimension=4)
  package = _package()
  try:
    stage = ParseStage(package, str(workspace), store)
    state = RunState()
    stage.run(state)
    # Every fixture file was admitted and covered.
    assert set(state.parse.present_files) == {
        "Broken.java", "Circle.java", "Color.java", "OrderService.java", "Payment.java",
        "Shape.java"
    }
    assert state.parse.scope_source == "fallback"
    assert state.parse.scope_files == 6
    # File texts were persisted (the stage stamps the store).
    assert store.get_file("local:inv", "Payment.java") is not None
    assert store.get_file("local:inv", "OrderService.java") is not None
    # The observed import root was published onto the package record.
    assert "com" in (package.import_roots or ())
    assert package.import_origin == "observed"
    # Zero-symbol files: none (every fixture yields at least the type).
    assert not state.parse.zero_symbol_files
  finally:
    store.close()


def test_demo_repo_java_package(tmp_path):
  """The demo repo's Java package parses end to end with real edges."""
  from ai_librarian.indexer.parse_stage import ParseStage
  from ai_librarian.indexer.run_state import RunState
  from ai_librarian.models import PackageRecord
  from ai_librarian.storage.sqlite_store import SQLiteIndexStore

  workspace = tmp_path / "inv"
  workspace.mkdir()
  src = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "e2e",
                     "demo_repo_java")
  for dirpath, _dirs, filenames in os.walk(src):
    for name in filenames:
      rel = os.path.relpath(os.path.join(dirpath, name), src)
      dest = workspace / rel
      dest.parent.mkdir(parents=True, exist_ok=True)
      shutil.copy(os.path.join(dirpath, name), dest)
  store = SQLiteIndexStore(str(tmp_path / "index.db"), embedding_dimension=4)
  package = PackageRecord(
      package_id="local:inv",
      name="inv",
      version="v1",
      language="java",
      origin_type="local",
      root_folder_name="inv",
  )
  try:
    stage = ParseStage(package, str(workspace), store)
    state = RunState()
    stage.run(state)
    # All five demo files admitted.
    assert set(state.parse.present_files) == {
        "com/acme/inventory/Inventory.java",
        "com/acme/inventory/Item.java",
        "com/acme/inventory/Picker.java",
        "com/acme/inventory/Report.java",
        "com/acme/inventory/Sku.java",
        "com/acme/inventory/Zone.java",
    }
    # Import roots derive from the package declarations.
    assert "com" in (package.import_roots or ())
    assert package.import_origin == "observed"
  finally:
    store.close()
