"""PostgreSQL storage tests.

Runs the backend-agnostic `StorageContractSuite` against a real
Postgres server provisioned by the `pgserver` embedded wheel (which
bundles pgvector). Skipped when the wheel is unavailable — most
notably on Python 3.13+, where pgserver publishes no wheels yet.
"""

from uuid import uuid4

import pytest

pytest.importorskip("psycopg", reason="psycopg not installed")

pgserver = pytest.importorskip(
    "pgserver",
    reason="pgserver wheel unavailable (no wheels for this Python version;"
    " embedded Postgres requires CPython 3.9-3.12)")

from ai_librarian.storage.postgres_store import PostgresIndexStore  # noqa: E402
from tests.python._storage_contract_suite import StorageContractSuite  # noqa: E402


class TestPostgresStorage(StorageContractSuite):

  @pytest.fixture(scope="class")
  def pg_server(self, tmp_path_factory):
    """One embedded Postgres for the whole test class: initdb plus
    postmaster boot cost ~5s and would otherwise dominate every test."""
    server = pgserver.get_server(tmp_path_factory.mktemp("pgdata"))
    yield server
    server.cleanup()

  @pytest.fixture
  def store(self, pg_server):
    """One throwaway database per test: ~50ms, full isolation."""
    dbname = "t_" + uuid4().hex
    pg_server.psql(f"CREATE DATABASE {dbname};")
    store = PostgresIndexStore(pg_server.get_uri(database=dbname))
    yield store
    store.close()
    pg_server.psql(f"DROP DATABASE {dbname} WITH (FORCE);")


class TestHnswInfra(TestPostgresStorage):
  """Infrastructure assertions that need the same fixture stack."""

  def test_hnsw_index_exists(self, store):
    with store._conn_lock:  # noqa: SLF001 - infra check, not behavior
      row = store._conn.execute("SELECT indexname FROM pg_indexes"
                                " WHERE tablename = 'symbols_vec'").fetchall()
    assert row, "expected an index on symbols_vec"
