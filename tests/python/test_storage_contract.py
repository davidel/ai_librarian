"""IndexStore base-contract tests.

Exercises the interface defaults a second backend can rely on without
touching SQLite internals: the context-manager lifecycle and the
abstract domain methods.
"""

import pytest

from ai_librarian.storage.base import IndexStore, UnsupportedCapabilityError


class _MinimalBackend(IndexStore):
  """Implements only the required KV primitives; nothing else."""

  CAPABILITIES = frozenset()

  def __init__(self):
    self.closed = False

  def close(self):
    # Observe that the base default actually runs, then delegate to it.
    self.closed = True
    super().close()

  def get(self, kind, key):
    return None

  def set(self, kind, key, blob):
    return None

  def delete(self, kind, key):
    return None

  def scan(self, kind):
    return []
    yield  # pragma: no cover - makes scan a generator, as the contract says

  def kind_size(self, kind):
    return 0


def test_context_manager_closes_on_exit():
  store = _MinimalBackend()
  with store as entered:
    assert entered is store
  assert store.closed


def test_context_manager_closes_on_exception():
  store = _MinimalBackend()
  with pytest.raises(RuntimeError):
    with store:
      raise RuntimeError("boom")
  assert store.closed


def test_default_close_is_idempotent():
  store = _MinimalBackend()
  store.close()
  store.close()
  assert store.closed


@pytest.mark.parametrize("method, args", [
    ("upsert_symbol", (object(),)),
    ("get_symbol", ("sym:1",)),
    ("delete_symbol", ("sym:1",)),
    ("upsert_package", (object(),)),
    ("get_package", ("pkg:1",)),
    ("delete_package", ("pkg:1",)),
])
def test_domain_methods_are_abstract(method, args):
  store = _MinimalBackend()
  with pytest.raises(NotImplementedError):
    getattr(store, method)(*args)


def test_capability_guarded_methods_raise_on_minimal_backend():
  """A capability-less backend refuses search/transaction loudly.

  The public wrappers must check `CAPABILITIES` before dispatching to
  the `_`-prefixed implementations, so a backend that only implements
  the KV core still satisfies the contract: unsupported optional
  operations fail with `UnsupportedCapabilityError`, never with an
  AttributeError from a missing `_search_text` etc.
  """
  store = _MinimalBackend()
  with pytest.raises(UnsupportedCapabilityError):
    store.search_text("query", "python")
  with pytest.raises(UnsupportedCapabilityError):
    store.search_vector([0.0], "python")
  with store.transaction():
    pass  # no CAP_ATOMIC_MULTI_KEY: falls back to the no-op context


def test_dependencies_defaults_to_empty():
  assert _MinimalBackend().dependencies("sym:1") == []
