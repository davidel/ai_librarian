"""Dispatch tests for the postgres URI schemes.

External-server dispatch is tested with a mocked backend class (no live
server needed); the embedded scheme runs a real pgserver instance.
"""

import pytest

pytest.importorskip("psycopg", reason="psycopg not installed")

pgserver = pytest.importorskip(
    "pgserver", reason="pgserver wheel unavailable on this Python version")

from ai_librarian.storage.base import (  # noqa: E402, I001
    IndexStore, StorageRegistration, UnsupportedCapabilityError,
    open_index_store,
)
from ai_librarian.storage.postgres_store import PostgresIndexStore  # noqa: E402


class TestPostgresDispatch:
  """`open_index_store` scheme dispatch, with the store mocked out."""

  @pytest.fixture(autouse=True)
  def fake_store(self, monkeypatch):
    """Stub PostgresIndexStore so no server is needed to test dispatch.

    The registry holds the class reference captured at discovery time,
    so the stub is installed on the registry entry itself — patching
    the module attribute would not affect dispatch."""
    created = []

    class _FakePostgresStore(IndexStore):

      def __init__(self, uri="", **kwargs):
        self.uri = uri
        self.kwargs = kwargs
        self.closed = False
        created.append(self)

      def close(self):
        self.closed = True

    from ai_librarian.storage import base
    monkeypatch.setattr("ai_librarian.storage.postgres_store.PostgresIndexStore",
                        _FakePostgresStore)
    monkeypatch.setattr(base._REGISTRY, "_by_scheme",
                        dict(base._REGISTRY._by_scheme,
                             **{"postgres": StorageRegistration(
                                 "postgres", _FakePostgresStore)}))
    self.created = created
    return created

  def test_postgres_scheme_dispatches_to_store(self):
    store = open_index_store("postgres://user:secret@dbhost:5432/ai_librarian",
                             embedding_dimension=768,
                             embedding_model="test-model")
    assert isinstance(store, IndexStore)
    assert store.uri == "postgres://user:secret@dbhost:5432/ai_librarian"
    assert store.kwargs["embedding_dimension"] == 768
    assert store.kwargs["embedding_model"] == "test-model"
    store.close()
    assert store.closed

  def test_postgres_uri_reaches_backend_untouched(self):
    """The network URI must arrive exactly as configured: the raw
    remainder from parse_index_store_uri is the backend's contract."""
    uri = "postgres://u:p@h:5432/db?sslmode=require"
    store = open_index_store(uri)
    assert store.uri == uri


class TestEmbeddedDispatch:

  def test_embed_scheme_boots_server_and_wires_store(self, tmp_path):
    store = open_index_store(f"postgres-embed:{tmp_path / 'pgdata'}")
    try:
      assert isinstance(store, PostgresIndexStore)
      # The store must see a socket URI into the embedded server, not
      # the postgres-embed: prefix.
      assert store._uri.startswith("postgresql://")
      assert str(tmp_path) in store._uri
      store.set("package", "smoke", {"v": 1})
      assert store.get("package", "smoke") == {"v": 1}
    finally:
      store.close()

  def test_embed_scheme_reuses_same_datadir(self, tmp_path):
    """pgserver's registry keys by path: a second open on the same dir
    must not fail on a postmaster lock conflict."""
    first = open_index_store(f"postgres-embed:{tmp_path / 'pgdata'}")
    try:
      second = open_index_store(f"postgres-embed:{tmp_path / 'pgdata'}")
      second.close()
    finally:
      first.close()

  def test_embed_scheme_requires_datadir(self):
    with pytest.raises(UnsupportedCapabilityError):
      open_index_store("postgres-embed:")

  def test_embed_scheme_missing_wheel_is_loud(self, monkeypatch):
    import builtins
    real_import = builtins.__import__

    def _no_pgserver(name, *args, **kwargs):
      if name == "pgserver":
        raise ImportError("No module named 'pgserver'")
      return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_pgserver)
    # The backend imports cleanly without the wheel (registration is
    # the import's only side effect); the wheel load is deferred into
    # the factory, so the failure is the natural ImportError, raised
    # when the constructor runs — loud, but not a synthetic
    # UnsupportedCapabilityError.
    with pytest.raises(ImportError, match="No module named 'pgserver'"):
      open_index_store("postgres-embed:/tmp/whatever")
