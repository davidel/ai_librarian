"""PostgreSQL backend for IndexStore.

Mirrors the SQLite backend's storage layout on a real server:
relational tables (`packages`, `symbols`, `symbol_dependencies`) plus
a tsvector lexical table and a pgvector `vector(N)` table, in one
database. Symbol upserts write the KV record, FTS row, vector row, and
filestamp keys in one SQL transaction, so a crash mid-write can never
leave a symbol half-searchable.

Opened via `open_index_store()` with URI schemes:

  postgres://user:pass@host:port/dbname   external server
  postgres-embed:<data-dir>               embedded pgserver wheel
                                          (provisioning shim; the
                                          backend sees a socket URI)

Storage layout (one Postgres database):

  meta                 key/value config records (pinned config,
                       `completed:*` markers)
  kv_symbol / kv_package / kv_filestamp
                       KV primitives: one table per kind, JSONB blobs
  packages             domain projection of package records
  symbols              domain projection of symbol records
  symbol_dependencies  callee edges, indexed both directions
  symbols_fts          tsvector over qualified_name/summary/keywords/
                       parameters_desc values; GIN-indexed
  symbols_vec          pgvector vector(N) column; HNSW cosine index
  file_ref             (package_id, relative_path) -> blob_hash
  blob                 content-addressed, gzip-compressed sources

Search semantics match the SQLite backend: `search_text` ranks with
ts_rank (BM25-equivalent direction: higher = better), `search_vector`
uses `<=>` cosine distance negated so higher = better. Unlike sqlite-
vec, pgvector's HNSW index supports pre-filtering, so the language
filter runs inside the index scan — no over-fetch loop.

Concurrency: one psycopg connection guarded by a threading.Lock (the
pipeline shares the store across worker threads), with a transaction
depth counter for the non-nestable `transaction()` context manager —
same discipline as the SQLite backend. Connections are opened lazily
per store instance; forked processes must re-open their own store.
"""

import contextlib
import gzip
import hashlib
import logging
import re
import threading

from psycopg.types.json import Json

from ai_librarian.storage.base import (
    CAP_ATOMIC_MULTI_KEY,
    CAP_TEXT_SEARCH,
    CAP_VECTOR_SEARCH,
    EmbeddingDimensionError,
    IndexStore,
)

__all__ = ["PostgresIndexStore"]

_LOG = logging.getLogger(__name__)

try:
  import psycopg
except ImportError as _import_error:  # pragma: no cover - env-dependent
  raise ImportError("psycopg is required for the postgres backend; install it with "
                    "pip install 'ai-librarian[postgres]'") from _import_error

_DEFAULT_DIM = 768
_PINNED_CONFIG_KEY = "pinned_config"

_KV_KINDS = ("symbol", "package", "filestamp")

# Canonical language keys map to Postgres text-search configurations.
# The set is deliberately tiny: Postgres ships a fixed catalogue, and
# `simple` (no stemming) is a safe fallback for any language.
_PG_TEXT_CONFIGS = {
    "cpp": "english",
    "go": "english",
    "java": "english",
    "js": "english",
    "python": "english",
    "rust": "english",
    "sv": "simple",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS packages (
  package_id TEXT PRIMARY KEY,
  version TEXT NOT NULL,
  language TEXT NOT NULL,
  origin_type TEXT NOT NULL,
  repo_url TEXT,
  root_folder_name TEXT NOT NULL,
  repo_subpath TEXT NOT NULL DEFAULT '',
  install_spec JSONB,
  extra JSONB NOT NULL DEFAULT '{{}}'::jsonb
);
CREATE TABLE IF NOT EXISTS symbols (
  symbol_id TEXT PRIMARY KEY,
  package_id TEXT NOT NULL,
  language TEXT NOT NULL,
  parent_symbol_id TEXT,
  kind TEXT NOT NULL,
  qualified_name TEXT NOT NULL,
  signature TEXT NOT NULL,
  summary TEXT NOT NULL,
  parameters_desc JSONB NOT NULL DEFAULT '{{}}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_symbols_package ON symbols (package_id);
CREATE TABLE IF NOT EXISTS symbol_dependencies (
  symbol_id TEXT NOT NULL,
  dependency_id TEXT NOT NULL,
  PRIMARY KEY (symbol_id, dependency_id)
);
CREATE INDEX IF NOT EXISTS idx_symbol_deps_reverse
  ON symbol_dependencies (dependency_id);
CREATE TABLE IF NOT EXISTS symbols_fts (
  symbol_id TEXT PRIMARY KEY REFERENCES symbols(symbol_id) ON DELETE CASCADE,
  language TEXT NOT NULL,
  document tsvector NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_symbols_fts_doc
  ON symbols_fts USING gin (document);
CREATE TABLE IF NOT EXISTS symbols_vec (
  symbol_id TEXT PRIMARY KEY REFERENCES symbols(symbol_id) ON DELETE CASCADE,
  embedding vector({dim})
);
CREATE TABLE IF NOT EXISTS kv_symbol (
  key TEXT PRIMARY KEY,
  blob JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS kv_package (
  key TEXT PRIMARY KEY,
  blob JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS kv_filestamp (
  key TEXT PRIMARY KEY,
  blob JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS file_ref (
  package_id TEXT NOT NULL,
  relative_path TEXT NOT NULL,
  blob_hash TEXT NOT NULL,
  PRIMARY KEY (package_id, relative_path)
);
CREATE TABLE IF NOT EXISTS blob (
  hash TEXT PRIMARY KEY,
  data BYTEA NOT NULL
);
"""


def _fts_document(symbol):
  """Concatenated indexable text; parameter *names* are never indexed."""
  params = " ".join((symbol.parameters_desc or {}).values())
  keywords = " ".join(getattr(symbol, "keywords", None) or ())
  return " ".join(part for part in (symbol.qualified_name, symbol.summary, keywords,
                                    params) if part)


def _pin_tsvector(config, document):
  """Format one tsvector literal with the language's text-search config."""
  return psycopg.sql.SQL("to_tsvector({cfg}, {doc})").format(
      cfg=psycopg.sql.Literal(_PG_TEXT_CONFIGS.get(config, "simple")),
      doc=psycopg.sql.Literal(document))


class _ConnectionTransaction:
  """Opt-in transaction scope: commit on exit, rollback on error.

  Non-nestable: opening one while another is active raises. Unscoped
  methods stay on the autocommit path; transactions wrap multi-key
  writes so a crash cannot leave partial state.
  """

  def __init__(self, store):
    self._store = store

  def __enter__(self):
    if self._store._txn_depth > 0:
      raise RuntimeError("IndexStore transactions are not nestable")
    self._store._conn_lock.acquire()
    try:
      self._store._conn.execute("BEGIN")
    except BaseException:
      self._store._conn_lock.release()
      raise
    self._store._txn_depth += 1
    return self

  def __exit__(self, exc_type, exc_value, traceback):
    try:
      if exc_type is None:
        self._store._conn.commit()
      else:
        self._store._conn.rollback()
    finally:
      self._store._txn_depth -= 1
      self._store._conn_lock.release()
    return False


class PostgresIndexStore(IndexStore):
  """PostgreSQL backend; opened via `open_index_store('postgres:...')`.

  The connection is created lazily by `_connect` (the embedded
  provisioning shim subclasses and overrides it); everything else is
  scheme-agnostic.
  """

  CAPABILITIES = frozenset({
      CAP_TEXT_SEARCH,
      CAP_VECTOR_SEARCH,
      CAP_ATOMIC_MULTI_KEY,
  })

  def __init__(self,
               uri="",
               embedding_dimension=None,
               embedding_model=None,
               **_ignored):
    """Open (creating schema if needed) a Postgres index store.

    `uri` is a `postgres://` connection string (or a bare DSN for the
    embedded shim). `embedding_dimension` is required for vector
    search and must match every embedding width written into the
    store; the width is pinned in the config record like SQLite's.
    """
    self._uri = uri
    self._conn_lock = threading.Lock()
    self._txn_depth = 0
    self._scope_depth = 0
    self._conn = None
    self._embedding_dimension = int(embedding_dimension or _DEFAULT_DIM)
    self._connect()
    try:
      self._ensure_schema()
      self._reconcile_pinned_config(embedding_dimension, embedding_model)
    except BaseException:
      self.close()
      raise

  # ---- Connection & schema --------------------------------------------

  def _connect(self):
    self._conn = psycopg.connect(self._uri, autocommit=True)

  def _ensure_schema(self):
    with self._conn_lock:
      # pgvector is a per-database extension: a fresh database needs it
      # enabled before the vector(N) column can be created. Idempotent.
      self._conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
      self._conn.execute(_SCHEMA.format(dim=self._embedding_dimension))

  def _reconcile_pinned_config(self, embedding_dimension, embedding_model):
    """Pin or verify the embedding facts against the config record.

    Fresh store: write the record with the offered values (None stays
    unpinned). Existing store: a disagreeing offer is refused with
    `EmbeddingDimensionError` — the fatal "no run starts" case, since
    mixing vectors from incompatible models corrupts search silently.
    """
    pinned = self.get_pinned_config() or {}
    offered = {
        "embedding_dimension":
            int(embedding_dimension) if embedding_dimension is not None else None,
        "embedding_model":
            embedding_model,
    }
    merged = dict(pinned)
    needs_write = False
    for field, value in offered.items():
      stored = pinned.get(field)
      if stored is None and value is not None:
        merged[field] = value
        needs_write = True
      elif value is None or value == stored:
        merged[field] = stored
      else:
        self.close()
        raise EmbeddingDimensionError(
            f"Index store is pinned to {field}={stored!r} but this run "
            f"offered {value!r}; fix the [llm.*.embedding] config to "
            "match, or delete the index store and reindex")
    self._embedding_dimension = int(merged["embedding_dimension"] or _DEFAULT_DIM)
    if needs_write or merged != pinned:
      self.pin_config(merged)

  # ---- KV primitives ---------------------------------------------------

  def _require_kind(self, kind):
    if kind in _KV_KINDS:
      return f"kv_{kind}"
    raise KeyError(f"Unknown KV kind {kind!r} (have {sorted(_KV_KINDS)!r})")

  @contextlib.contextmanager
  def _write_scope(self):
    """Serialized autocommit scope outside explicit transactions.

    A commit inside an explicit transaction scope would end it early;
    there the transaction itself owns commit/rollback. The lock makes
    the shared connection safe for the pipeline's worker threads.

    Reentrant on the same thread: domain methods compose (delete_package
    calls delete_package_files), so nesting increments a depth counter
    and only the outermost scope holds the lock and commits. Different
    from `transaction()`, which is explicitly non-nestable.
    """
    if self._txn_depth > 0 or self._scope_depth > 0:
      self._scope_depth += 1
      try:
        yield
      finally:
        self._scope_depth -= 1
    else:
      with self._conn_lock:
        self._scope_depth += 1
        try:
          yield
          self._conn.commit()
        except BaseException:
          self._conn.rollback()
          raise
        finally:
          self._scope_depth -= 1

  def get(self, kind, key):
    """Return the JSON blob stored under (kind, key), or None if absent."""
    table = self._require_kind(kind)
    with self._conn_lock:
      row = self._conn.execute(f"SELECT blob FROM {table} WHERE key = %s",
                               (key,)).fetchone()
    return row[0] if row else None

  def set(self, kind, key, blob):
    """Store the JSON `blob` under (kind, key), replacing any existing."""
    table = self._require_kind(kind)
    with self._write_scope():
      self._conn.execute(
          f"INSERT INTO {table} (key, blob) VALUES (%s, %s)"
          " ON CONFLICT (key) DO UPDATE SET blob = EXCLUDED.blob",
          (key, Json(blob)),
      )

  def delete(self, kind, key):
    """Remove the record stored under (kind, key), if any."""
    table = self._require_kind(kind)
    with self._write_scope():
      self._conn.execute(f"DELETE FROM {table} WHERE key = %s", (key,))

  def scan(self, kind):
    """Yield every JSON record (deserialized value) stored under `kind`.

    Ordering is backend-defined; callers must not rely on any
    particular key order.
    """
    table = self._require_kind(kind)
    # Rows are materialized inside the lock: the generator stays lazy
    # for the caller, while the cursor cannot outlive the lock window
    # in which the connection is safe to use.
    with self._conn_lock:
      rows = self._conn.execute(f"SELECT blob FROM {table}").fetchall()
    for (blob,) in rows:
      yield blob

  def kind_size(self, kind):
    """Return the number of records stored under `kind`."""
    table = self._require_kind(kind)
    with self._conn_lock:
      row = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return row[0]

  # ---- Bookkeeping markers & pinned config ------------------------------

  def set_completed(self, marker):
    """Record that the named pipeline stage/package is complete."""
    with self._write_scope():
      self._conn.execute(
          "INSERT INTO meta (key, value) VALUES (%s, %s)"
          " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
          (f"completed:{marker}", Json(True)),
      )

  def is_completed(self, marker):
    """Return True if `marker` was previously recorded complete."""
    with self._conn_lock:
      row = self._conn.execute("SELECT value FROM meta WHERE key = %s",
                               (f"completed:{marker}",)).fetchone()
    return row is not None

  def get_pinned_config(self):
    """Return the pinned config record as a dict, or None if unpinned."""
    with self._conn_lock:
      row = self._conn.execute("SELECT value FROM meta WHERE key = %s",
                               (_PINNED_CONFIG_KEY,)).fetchone()
    return row[0] if row else None

  def pin_config(self, config):
    """Replace the pinned config record with `config` (one JSON dict)."""
    with self._write_scope():
      self._conn.execute(
          "INSERT INTO meta (key, value) VALUES (%s, %s)"
          " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
          (_PINNED_CONFIG_KEY, Json(config)),
      )

  # ---- Source files -----------------------------------------------------

  def get_file(self, package_id, relative_path):
    """Return stored source text for one file, or None when absent."""
    with self._conn_lock:
      row = self._conn.execute(
          "SELECT blob.data FROM file_ref"
          " JOIN blob ON blob.hash = file_ref.blob_hash"
          " WHERE file_ref.package_id = %s AND file_ref.relative_path = %s",
          (package_id, relative_path)).fetchone()
    if row is None:
      return None
    try:
      return gzip.decompress(bytes(row[0])).decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
      _LOG.warning("Stored source blob for %s:%s is unreadable: %s", package_id,
                   relative_path, error)
      return None

  def put_file(self, package_id, relative_path, text):
    """Store source text for one file; identical content is idempotent."""
    compressed = gzip.compress(text.encode("utf-8"))
    digest = hashlib.sha256(compressed).hexdigest()
    with self._write_scope():
      self._conn.execute(
          "INSERT INTO blob (hash, data) VALUES (%s, %s)"
          " ON CONFLICT (hash) DO NOTHING", (digest, compressed))
      self._conn.execute(
          "INSERT INTO file_ref (package_id, relative_path, blob_hash)"
          " VALUES (%s, %s, %s)"
          " ON CONFLICT (package_id, relative_path)"
          " DO UPDATE SET blob_hash = EXCLUDED.blob_hash",
          (package_id, relative_path, digest))

  def _gc_unreferenced_blobs(self):
    self._conn.execute("DELETE FROM blob WHERE hash NOT IN"
                       " (SELECT DISTINCT blob_hash FROM file_ref)")

  def delete_package_files(self, package_id, keep_paths=None):
    """Delete stored file references for a package.

    When ``keep_paths`` is None, every reference for the package is
    removed. Otherwise only references outside ``keep_paths`` are
    removed. Unreferenced content blobs are garbage-collected
    immediately (single-server, transactional GC). Returns the number
    of file references removed.
    """
    with self._write_scope():
      if keep_paths is None:
        cursor = self._conn.execute("DELETE FROM file_ref WHERE package_id = %s",
                                    (package_id,))
        removed = cursor.rowcount
      else:
        keep = set(keep_paths)
        rows = self._conn.execute(
            "SELECT relative_path FROM file_ref WHERE package_id = %s",
            (package_id,)).fetchall()
        stale = [row[0] for row in rows if row[0] not in keep]
        for relative_path in stale:
          self._conn.execute(
              "DELETE FROM file_ref"
              " WHERE package_id = %s AND relative_path = %s",
              (package_id, relative_path))
        removed = len(stale)
      self._gc_unreferenced_blobs()
    return removed

  # ---- Domain methods ----------------------------------------------------

  def upsert_symbol(self, symbol, dependencies=(), embedding=None, filestamps=()):
    """One-transaction symbol upsert (KV + relational + FTS + vec +
    filestamps), mirroring the SQLite backend's seven-step write.

    A width mismatch raises `EmbeddingDimensionError` before any row
    is deleted or written, so the caller can defer the item without
    corrupting the store.
    """
    record = symbol.to_dict()
    document = _fts_document(symbol)
    # Width check *before* any write: a mismatch must leave the store
    # untouched so the caller can defer the item without corruption.
    if embedding is not None and len(embedding) != self._embedding_dimension:
      raise EmbeddingDimensionError(
          f"{symbol.symbol_id}: embedding width {len(embedding)} does"
          f" not match the store's configured dimension"
          f" ({self._embedding_dimension}); re-embed with the model"
          " the store was built for")
    with self._write_scope():
      # 1) KV record
      self._conn.execute(
          "INSERT INTO kv_symbol (key, blob) VALUES (%s, %s)"
          " ON CONFLICT (key) DO UPDATE SET blob = EXCLUDED.blob",
          (symbol.symbol_id, Json(record)))
      # 2) relational row
      self._conn.execute(
          "INSERT INTO symbols (symbol_id, package_id, language,"
          " parent_symbol_id, kind, qualified_name, signature, summary,"
          " parameters_desc) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
          " ON CONFLICT (symbol_id) DO UPDATE SET"
          " package_id = EXCLUDED.package_id,"
          " language = EXCLUDED.language,"
          " parent_symbol_id = EXCLUDED.parent_symbol_id,"
          " kind = EXCLUDED.kind,"
          " qualified_name = EXCLUDED.qualified_name,"
          " signature = EXCLUDED.signature,"
          " summary = EXCLUDED.summary,"
          " parameters_desc = EXCLUDED.parameters_desc",
          (symbol.symbol_id, symbol.package_id, symbol.language,
           symbol.parent_symbol_id, symbol.kind, symbol.qualified_name,
           symbol.signature, symbol.summary, Json(symbol.parameters_desc or {})))
      # 3) FTS row (replace semantics: delete + insert)
      self._conn.execute("DELETE FROM symbols_fts WHERE symbol_id = %s",
                         (symbol.symbol_id,))
      self._conn.execute(
          psycopg.sql.SQL("INSERT INTO symbols_fts (symbol_id, language, document)"
                          " VALUES ({sid}, {lang}, {tsv})").format(
                              sid=psycopg.sql.Literal(symbol.symbol_id),
                              lang=psycopg.sql.Literal(symbol.language),
                              tsv=_pin_tsvector(symbol.language, document)))
      # 4) vector row: replace.
      if embedding is not None:
        self._conn.execute("DELETE FROM symbols_vec WHERE symbol_id = %s",
                           (symbol.symbol_id,))
        self._conn.execute(
            "INSERT INTO symbols_vec (symbol_id, embedding)"
            " VALUES (%s, %s::vector)",
            (symbol.symbol_id, "[" + ",".join(repr(float(x)) for x in embedding) + "]"))
      # 5) filestamps
      for path_key, stamp in filestamps:
        self._conn.execute(
            "INSERT INTO kv_filestamp (key, blob) VALUES (%s, %s)"
            " ON CONFLICT (key) DO UPDATE SET blob = EXCLUDED.blob",
            (path_key, Json(stamp)))
      # 6) dependencies
      self._conn.execute("DELETE FROM symbol_dependencies WHERE symbol_id = %s",
                         (symbol.symbol_id,))
      for dep in dependencies:
        self._conn.execute(
            "INSERT INTO symbol_dependencies (symbol_id, dependency_id)"
            " VALUES (%s, %s) ON CONFLICT DO NOTHING", (symbol.symbol_id, dep))
    return symbol.symbol_id

  def get_symbol(self, symbol_id):
    """Return the persisted symbol record for `symbol_id`, or None."""
    return self.get("symbol", symbol_id)

  def dependencies(self, symbol_id):
    """Callee ids from the persisted edge table, insertion order kept."""
    with self._conn_lock:
      rows = self._conn.execute(
          "SELECT dependency_id FROM symbol_dependencies"
          " WHERE symbol_id = %s ORDER BY ctid", (symbol_id,)).fetchall()
    return [row[0] for row in rows]

  def delete_symbol(self, symbol_id):
    """Purge a symbol and all dependency edges touching it."""
    with self._write_scope():
      self._conn.execute("DELETE FROM symbols WHERE symbol_id = %s", (symbol_id,))
      self._conn.execute(
          "DELETE FROM symbol_dependencies"
          " WHERE symbol_id = %s OR dependency_id = %s", (symbol_id, symbol_id))
      self._conn.execute("DELETE FROM kv_symbol WHERE key = %s", (symbol_id,))

  def upsert_package(self, package):
    """Persist one `PackageRecord`, replacing any prior record with the
    same id."""
    with self._write_scope():
      self._conn.execute(
          "INSERT INTO packages (package_id, version, language,"
          " origin_type, repo_url, root_folder_name, repo_subpath,"
          " install_spec) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
          " ON CONFLICT (package_id) DO UPDATE SET"
          " version = EXCLUDED.version, language = EXCLUDED.language,"
          " origin_type = EXCLUDED.origin_type,"
          " repo_url = EXCLUDED.repo_url,"
          " root_folder_name = EXCLUDED.root_folder_name,"
          " repo_subpath = EXCLUDED.repo_subpath,"
          " install_spec = EXCLUDED.install_spec",
          (package.package_id, package.version, package.language, package.origin_type,
           package.repo_url, package.root_folder_name, package.repo_subpath,
           Json(package.install_spec.to_dict()) if package.install_spec else None))
      self._conn.execute(
          "INSERT INTO kv_package (key, blob) VALUES (%s, %s)"
          " ON CONFLICT (key) DO UPDATE SET blob = EXCLUDED.blob",
          (package.package_id, Json(package.to_dict())))

  def get_package(self, package_id):
    """Return the persisted package record for `package_id`, or None."""
    return self.get("package", package_id)

  def delete_package(self, package_id):
    """Purge a package and everything hanging off it.

    One atomic scope: package row, its symbols (relational + FTS + vec
    rows and the `index:*` side records), the `pkg:<id>:*` bookkeeping
    keys, stored source files, and every dependency edge touching the
    package's symbols. FTS/vec rows go via ON DELETE CASCADE.
    """
    with self._write_scope():
      # Edges first, while the symbols table can still enumerate the
      # package's symbol ids: rows from *and* to those symbols must go,
      # or stale ids survive in other packages' dependency lists.
      self._conn.execute(
          "DELETE FROM symbol_dependencies WHERE symbol_id IN"
          " (SELECT symbol_id FROM symbols WHERE package_id = %s)"
          " OR dependency_id IN"
          " (SELECT symbol_id FROM symbols WHERE package_id = %s)",
          (package_id, package_id))
      # FTS and vec rows go explicitly (not via CASCADE) so the edge
      # deletion above still sees the symbols table populated.
      self._conn.execute(
          "DELETE FROM symbols_fts WHERE symbol_id IN"
          " (SELECT symbol_id FROM symbols WHERE package_id = %s)", (package_id,))
      self._conn.execute(
          "DELETE FROM symbols_vec WHERE symbol_id IN"
          " (SELECT symbol_id FROM symbols WHERE package_id = %s)", (package_id,))
      self._conn.execute(
          "DELETE FROM kv_symbol WHERE key IN"
          " (SELECT symbol_id FROM symbols WHERE package_id = %s)"
          " OR key IN (SELECT 'index:' || symbol_id FROM symbols"
          " WHERE package_id = %s)"
          " OR key LIKE %s", (package_id, package_id, package_id + ":%"))
      self._conn.execute("DELETE FROM symbols WHERE package_id = %s", (package_id,))
      # kv_filestamp keys are `<package_id>:<relative_path>`; stale
      # resume state for a deleted package must go with the package.
      self._conn.execute("DELETE FROM kv_filestamp WHERE key LIKE %s",
                         (package_id + ":%",))
      self.delete_package_files(package_id)
      self._conn.execute("DELETE FROM packages WHERE package_id = %s", (package_id,))
      self._conn.execute("DELETE FROM kv_package WHERE key = %s", (package_id,))

  # ---- Search ---------------------------------------------------------

  def _search_text(self, query, language, limit=10):
    """tsvector search restricted to one language, up to `limit` hits.

    `plainto_tsquery` quotes/sanitizes user text the way the SQLite
    backend's token-quoting does; `ts_rank` is negation-free (already
    higher = better).
    """
    if limit <= 0:
      return []
    tokens = re.sub(r"[^\w ]+", " ", query).split()
    if not tokens:
      return []
    config = _PG_TEXT_CONFIGS.get(language, "simple")
    tsquery = " ".join(tokens)
    with self._conn_lock:
      rows = self._conn.execute(
          "SELECT f.symbol_id, ts_rank(f.document,"
          " plainto_tsquery(%s, %s)) AS rank"
          " FROM symbols_fts f"
          " WHERE f.language = %s"
          " AND f.document @@ plainto_tsquery(%s, %s)"
          " ORDER BY rank DESC LIMIT %s",
          (config, tsquery, language, config, tsquery, limit)).fetchall()
    return [{"symbol_id": r[0], "score": float(r[1])} for r in rows]

  def _search_vector(self, embedding, language, limit=10):
    """Nearest neighbours within one language, up to `limit` hits.

    pgvector's HNSW index supports pre-filtering, so the language
    predicate runs inside the scan — no over-fetch loop needed (the
    SQLite backend needs one because vec0 cannot filter). Score is
    negated cosine distance: higher = better.
    """
    if limit <= 0:
      return []
    with self._conn_lock:
      rows = self._conn.execute(
          "SELECT v.symbol_id, v.embedding <=> %s::vector AS distance"
          " FROM symbols_vec v"
          " JOIN symbols s ON s.symbol_id = v.symbol_id"
          " WHERE s.language = %s"
          " ORDER BY distance LIMIT %s",
          ("[" + ",".join(repr(float(x)) for x in embedding) + "]", language,
           limit)).fetchall()
    return [{"symbol_id": r[0], "score": -float(r[1])} for r in rows]

  # ---- Transactions & lifecycle -----------------------------------------

  def _transaction(self):
    return _ConnectionTransaction(self)

  def close(self):
    """Close the underlying connection; safe to call twice."""
    conn = getattr(self, "_conn", None)
    if conn is not None:
      with self._conn_lock:
        conn.close()
        self._conn = None
