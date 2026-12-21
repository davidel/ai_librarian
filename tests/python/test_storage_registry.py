"""Tests for the directory-enumeration storage registry in base.py.

Discovery contract: every `*_store.py` module next to `base.py` is
imported; modules declaring `STORAGE_INTERFACES` (a tuple of
`StorageRegistration`) contribute their schemes; modules without the
global register nothing. No wheel-import errors may leak through
discovery — they surface when a constructor runs.
"""

import importlib
import os
import sys

import pytest

from ai_librarian.storage.base import (
    StorageRegistration,
    UnsupportedCapabilityError,
    open_index_store,
)


class TestDiscovery:

  def test_all_builtin_schemes_discovered(self):
    # Every backend shipped in the package directory must be registered
    # by plain enumeration, without any import from the caller.
    store = open_index_store("sqlite::memory:")
    store.close()

  def test_unknown_scheme_lists_discovered_schemes(self):
    with pytest.raises(UnsupportedCapabilityError,
                       match=r"Unknown index_store_uri scheme 'nope'"):
      open_index_store("nope:somewhere")

  def test_missing_wheel_fails_at_constructor(self, monkeypatch, tmp_path):
    """A backend whose wheel is absent imports fine (registration
    happens at import; the wheel import is deferred into the class)
    and fails hard — a natural ImportError — when opened."""
    import builtins
    real_import = builtins.__import__

    def _no_lance(name, *args, **kwargs):
      if name == "lancedb" or name.startswith("lancedb."):
        raise ImportError("No module named 'lancedb'")
      return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_lance)
    monkeypatch.delitem(sys.modules, "lancedb", raising=False)
    with pytest.raises(ImportError, match="No module named 'lancedb'"):
      open_index_store(f"lance:{tmp_path / 'idx'}")

  def test_module_without_global_registers_nothing(self, tmp_path):
    """A `*_store.py` module without a `STORAGE_INTERFACES` global is a
    silent no-op for the registry — the naming convention is the hint,
    the global is the contract."""
    import ai_librarian.storage
    base = pytest.importorskip("ai_librarian.storage.base")
    helper = tmp_path / "zz_dummy_store.py"
    helper.write_text("X = 1  # no STORAGE_INTERFACES\n")
    # Drop it into the package directory temporarily.
    import shutil
    target = ai_librarian.storage.__path__[0] + "/zz_dummy_store.py"
    shutil.copy(str(helper), target)
    try:
      # Force a re-scan of the directory.
      base._REGISTRY.rescan()
      registry = base._REGISTRY
      assert "zz_dummy" not in registry._by_scheme
    finally:
      import os
      os.unlink(target)

  def test_duplicate_scheme_raises(self, tmp_path):
    """Two `*_store.py` modules claiming the same scheme collide
    loudly at discovery time."""
    import shutil

    import ai_librarian.storage
    base = pytest.importorskip("ai_librarian.storage.base")
    dup = tmp_path / "zz_dup_store.py"
    dup.write_text("from ai_librarian.storage.base import StorageRegistration\n"
                   "STORAGE_INTERFACES = (StorageRegistration('sqlite', object),)\n")
    target = os.path.join(ai_librarian.storage.__path__[0], "zz_dup_store.py")
    shutil.copy(str(dup), target)
    # The import system caches directory listings with 1-second mtime
    # granularity; force it to notice the freshly copied module.
    importlib.invalidate_caches()
    try:
      with pytest.raises(RuntimeError, match="'sqlite' registered by both"):
        base._REGISTRY.rescan()
    finally:
      # A colliding stub can never be part of a good registry: unlink
      # first, drop any half-imported module, then rescan cleanly.
      os.unlink(target)
      sys.modules.pop("ai_librarian.storage.zz_dup_store", None)
      base._REGISTRY.rescan()

  def test_registry_shape(self):
    base = pytest.importorskip("ai_librarian.storage.base")
    registry = base._REGISTRY.get("sqlite")
    assert isinstance(registry.store, type)
    assert registry.name == "sqlite"

  def test_registration_namedtuple_shape(self):
    name, store = StorageRegistration("sqlite", object)
    assert name == "sqlite"
    assert store is object
