"""SQLite backend for IndexStore.

Relational tables (`packages`, `symbols`, `symbol_dependencies`) plus
the FTS5 lexical table and the vec0 vector table, in one file. Symbol
upserts write the KV record, FTS row, vector row, and filestamp keys in
one SQLite transaction, so a crash mid-write can never leave a
symbol half-searchable. Opened via `open_index_store()` with
`index_store_uri` schemes `sqlite:`, `sqlite://`, or `sqlite:/`.

Storage layout (one SQLite file, WAL mode):

  meta            -> singleton key/value (schema version, store dim)
  packages        -> one row per indexed package (package_id PK)
  symbols         -> one row per symbol (symbol_id PK = package::qualname)
  symbol_dependencies -> edges (symbol_id, dependency_id) PK pair
  symbols_fts     -> FTS5 virtual table over symbol text
                     (qualified_name, summary, keywords, parameters_desc)
  symbols_vec     -> vec0 virtual table (symbol_id TEXT PK, embedding FLOAT[dim])
  kv_symbol       -> opaque JSON blob per symbol_id (the contract record)
  kv_package      -> opaque JSON blob per package_id
  kv_filestamp    -> opaque JSON blob per source file (content hash + mtime)
                   used by the re-parse pass to skip unchanged files

Write path for one symbol (_write_symbol_txn):

  1. Upsert package row if new (idempotent by package_id)
  2. Upsert symbol row (qualified_name, signature, summary, etc.)
  3. Upsert kv_symbol blob (full ExtractedSymbol as JSON)
  4. Insert/delete FTS5 row (kept in sync with symbol row)
  5. Insert/replace vec0 row (embedding vector, fixed width from store dim)
  6. Insert symbol_dependencies edges (call edges, import edges)
  7. Upsert kv_filestamp for the source file

All 7 steps run inside one SQLite transaction (BEGIN IMMEDIATE + commit),
so a crash mid-write can never leave a symbol half-indexed — either
all of it is visible, or none of it is.

Read path:

  get(kind, key)       -> JSON blob from the appropriate kv_* table
  scan(kind)           -> all rows from a kv_* table (used by gate for
                          building the index map of already-indexed packages)
  search_text(query)   -> FTS5 MATCH over symbols_fts
  search_vector(emb)   -> vec0 nearest-neighbor over symbols_vec
  search_hybrid(...)   -> (not yet implemented at store level; done in
                          query/engine.py as FTS + vec + RRF)

Concurrency:

  A single threading.Lock guards all connection access. SQLite is opened
  with check_same_thread=False so worker threads can share the
  connection, but every execute is serialized under the lock.
  Nested transactions are supported via _txn_depth (the pipeline's
  `transaction()` context manager) — depth > 0 means we're already
  inside an outer transaction, so the inner context is a no-op.
"""

import contextlib
import gzip
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading

import sqlite_vec

from ai_librarian.storage.base import (
    CAP_ATOMIC_MULTI_KEY,
    CAP_TEXT_SEARCH,
    CAP_VECTOR_SEARCH,
    EmbeddingDimensionError,
    IndexStore,
    StorageRegistration,
    UnsupportedCapabilityError,
    parse_index_store_uri,
)

__all__ = ["SQLiteIndexStore", "STORAGE_INTERFACES"]

_LOG = logging.getLogger(__name__)


def _like_escaped(text):
  """Escape SQL LIKE wildcards for a literal prefix match (ESCAPE '\\')."""
  return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


#: Default vec0 width; a store created without an explicit dimension
#: (tests, tooling) uses it. The pipeline passes the transport-probed
#: dimension so the store matches the embedding model exactly.
_DEFAULT_DIM = 768

#: Meta key holding the pinned config record (one JSON dict; see
#: `IndexStore.get_pinned_config`). The record pins the embedding model
#: and dimension so every run opening the store agrees on what built
#: the vectors; `version` gates its interpretation as fields are added.
#: Version 2 changed the symbol_id format (`{package_id}|{name}` with
#: the real package prefix); a version-1 record refuses the open so
#: stale rows built under the old format are deleted and reindexed
#: instead of being silently mixed with new-format ones.
_PINNED_CONFIG_KEY = "pinned_config"
_PINNED_CONFIG_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS packages (
  package_id TEXT PRIMARY KEY,
  version TEXT NOT NULL,
  language TEXT NOT NULL,
  origin_type TEXT NOT NULL,
  repo_url TEXT,
  root_folder_name TEXT NOT NULL,
  repo_subpath TEXT NOT NULL DEFAULT '',
  install_spec TEXT,
  extra TEXT NOT NULL DEFAULT '{{}}'
);
CREATE TABLE IF NOT EXISTS symbols (
  symbol_id TEXT PRIMARY KEY,
  package_id TEXT NOT NULL,
  language TEXT NOT NULL,
  parent_symbol_id TEXT,
  kind TEXT NOT NULL,
  qualified_name TEXT NOT NULL,
  signature TEXT,
  summary TEXT,
  parameters_desc TEXT
);
CREATE INDEX IF NOT EXISTS symbols_by_language ON symbols (language);
CREATE TABLE IF NOT EXISTS symbol_dependencies (
  symbol_id TEXT NOT NULL,
  dependency_id TEXT NOT NULL,
  PRIMARY KEY (symbol_id, dependency_id)
);
CREATE INDEX IF NOT EXISTS symbols_by_package ON symbols (package_id);
CREATE INDEX IF NOT EXISTS deps_by_symbol
  ON symbol_dependencies (symbol_id);
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts
  USING fts5(
    symbol_id UNINDEXED,
    qualified_name,
    summary,
    keywords,
    parameters_desc,
    tokenize='porter unicode61'
  );
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_vec
  USING vec0(symbol_id TEXT PRIMARY KEY, embedding FLOAT[{dim}]);
CREATE TABLE IF NOT EXISTS kv_symbol (
  key TEXT PRIMARY KEY,
  blob TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv_package (
  key TEXT PRIMARY KEY,
  blob TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv_filestamp (
  key TEXT PRIMARY KEY,
  blob TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS file_ref (
  package_id TEXT NOT NULL,
  relative_path TEXT NOT NULL,
  blob_hash TEXT NOT NULL,
  PRIMARY KEY (package_id, relative_path)
);
CREATE TABLE IF NOT EXISTS blob (
  hash TEXT PRIMARY KEY,
  data BLOB NOT NULL
);
"""

_KV_KINDS = ("symbol", "package", "filestamp")
_FILESTAMP_KIND = "filestamp"


def _expand_user_path(path):
  return os.path.expanduser(path)


class SQLiteIndexStore(IndexStore):
  """SQLite embedded backend; opened via `open_index_store('sqlite:...')`."""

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
    """Open (creating if needed) a SQLite index store at `uri`.

    `uri` may be a bare path, or `sqlite:<path>` / `sqlite://<path>` /
    `sqlite:///<path>` form where the leading `sqlite:` scheme and any
    following `//` are stripped. `embedding_dimension`
    is required for vector search and must match every embedding width
    written into `symbols_vec`.

    The dimension and model are pinned in the store's config record on
    first open; a later open supplying a different non-None value is
    refused with `EmbeddingDimensionError` — silently mixing vectors
    from incompatible models is worse than failing loudly. A value of
    None at open time adopts the pinned one (or the default width for
    a brand-new store), so store-only opens (tests, tooling) never
    poison a store with placeholder values.
    """
    # A bare path may itself contain a colon (`:memory:`, `a:b.db`);
    # only a genuine `sqlite:` scheme is stripped, everything else is
    # a literal path (with the legacy leading `//` strip).
    scheme, parsed = None, None
    try:
      scheme, parsed = parse_index_store_uri(uri)
    except UnsupportedCapabilityError:
      pass
    if scheme == "sqlite":
      # Local file form: strip one leading `//` so `sqlite:<path>`,
      # `sqlite://<path>` and `sqlite:///<path>` all resolve to the
      # same path. Network schemes are untouched by the parser, so
      # this strip belongs here and only here.
      path = parsed[2:] if parsed.startswith("//") else parsed
    else:
      path = uri[2:] if uri.startswith("//") else uri
    self.path = _expand_user_path(path)
    if not self.path:
      raise UnsupportedCapabilityError(
          "The sqlite store requires a path: `sqlite:<path>` or `sqlite://<path>`"
          " (e.g. `sqlite://~/.ai_librarian/index.db`)")
    if self.path != ":memory:":
      os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
    # The pipeline drives reads and upserts from worker threads; the
    # single shared connection is therefore guarded by a lock instead
    # of the default thread-affinity check. With check_same_thread
    # disabled the caller must serialize *all* connection use — reads
    # included: interleaved executes and statement-cache reuse corrupt
    # in-flight queries, and a worker's BEGIN/COMMIT can land inside
    # another thread's explicit transaction (the "bad parameter or
    # other API misuse" failure mode).
    self._conn_lock = threading.RLock()
    self._conn = sqlite3.connect(self.path, check_same_thread=False)
    # WAL journal mode: a COMMIT stops fsyncing the rollback journal —
    # the default mode pays one ext4 journal commit (~8ms on spinning
    # docker volumes) per write, which turned a ~100k-write abseil
    # index into ~15 minutes of jbd2 waits at 0% CPU. Under WAL,
    # commits append to the -wal file and the fsync happens at
    # checkpoint time; `synchronous=NORMAL` is the standard pairing —
    # crash-safe for process death (the failure mode the store's
    # transaction scopes target), still atomic, and a persistent DB
    # property set once here.
    self._conn.execute("PRAGMA journal_mode=WAL")
    self._conn.execute("PRAGMA synchronous=NORMAL")
    # Extension loading is opt-in per connection in the sqlite3 module:
    # some CPython builds allow loads by default, others raise
    # "not authorized". Build variants compiled with
    # SQLITE_OMIT_LOAD_EXTENSION lack the method entirely, so gate it.
    if hasattr(self._conn, "enable_load_extension"):
      self._conn.enable_load_extension(True)
    sqlite_vec.load(self._conn)
    # The vec0 table's width must match the embedding transport's
    # output; the pipeline probes that dimension and passes it here.
    # The width is pinned in the config record below: a fresh store is
    # created at the offered (or default) width, an existing store
    # keeps its pinned width and a disagreeing offer is refused.
    self._embedding_dimension = int(embedding_dimension or _DEFAULT_DIM)
    # Depth of open explicit transactions (non-nestable).
    self._txn_depth = 0
    with self._conn:
      self._conn.executescript(
          _SCHEMA.format(dim=int(embedding_dimension or _DEFAULT_DIM)))
    self._reconcile_pinned_config(embedding_dimension, embedding_model)

  def _reconcile_pinned_config(self, embedding_dimension, embedding_model):
    """Pin or verify the embedding facts against the config record.

    Fresh store: write the record with the offered values (None stays
    unpinned). Legacy store (vec0 exists, no record): backfill the
    dimension from the vec0 DDL — the table's own width is recoverable
    ground truth — then verify as usual. Existing record: a None
    field adopts the pinned value; a pinned None field adopts and
    rewrites the offered value (the one-way upgrade that keeps
    store-only opens from poisoning the record); two different
    non-None values refuse the open. The effective dimension is left
    in `self._embedding_dimension` either way.
    """
    offered_dimension = (None
                         if embedding_dimension is None else int(embedding_dimension))
    pinned = self.get_pinned_config()
    # A synthesized record (fresh or legacy store) must always be
    # written; only a record read back from meta may skip the write
    # when nothing adopted a new value.
    needs_write = pinned is None
    if pinned is None:
      pinned = {
          "version": _PINNED_CONFIG_VERSION,
          "embedding_model": None,
          "embedding_dimension": self._vec0_dimension(),
      }
    stored_version = pinned.get("version")
    if pinned is not None and stored_version != _PINNED_CONFIG_VERSION:
      self.close()
      raise EmbeddingDimensionError(
          f"Index store was built with pinned config version "
          f"{stored_version!r}; this build expects version "
          f"{_PINNED_CONFIG_VERSION} (symbol_id format changed). "
          "Delete the index store and reindex.")
    merged = dict(pinned)
    merged["version"] = _PINNED_CONFIG_VERSION
    for field, offered in (("embedding_dimension", offered_dimension),
                           ("embedding_model", embedding_model)):
      stored = pinned.get(field)
      if stored is None:
        merged[field] = offered
      elif offered is None or offered == stored:
        merged[field] = stored
      else:
        self.close()
        raise EmbeddingDimensionError(
            f"Index store is pinned to {field}={stored!r} but this run "
            f"offered {offered!r}; fix the [llm.*.embedding] config to "
            "match, or delete the index store and reindex")
    self._embedding_dimension = int(merged["embedding_dimension"])
    if needs_write or merged != pinned:
      self.pin_config(merged)

  def _vec0_dimension(self):
    """Width declared by the existing vec0 table, or the default.

    Reads the table's DDL from sqlite_master; the FLOAT[n] clause is
    unambiguous and sqlite-vec (loaded on this connection) wrote it.
    Returns the fallback when the table is absent or unparseable —
    after `executescript` it always exists, so the fallback only
    documents intent.
    """
    with self._conn_lock:
      row = self._conn.execute(
          "SELECT sql FROM sqlite_master WHERE name = 'symbols_vec'",).fetchone()
    if row is not None and row[0]:
      match = re.search(r"FLOAT\[(\d+)\]", row[0], re.IGNORECASE)
      if match:
        return int(match.group(1))
    return _DEFAULT_DIM

  @contextlib.contextmanager
  def _write_scope(self):
    """Serialized autocommit scope outside explicit transactions.

    A nested `with self._conn:` would commit an enclosing transaction
    early; inside an explicit scope the transaction itself owns the
    commit/rollback. The lock makes the shared connection safe for the
    pipeline's worker threads.
    """
    if self._txn_depth > 0:
      yield
    else:
      with self._conn_lock:
        with self._conn:
          yield

  def _require_kind(self, kind):
    if kind in _KV_KINDS:
      return f"kv_{kind}"
    raise KeyError(f"Unknown KV kind {kind!r} (have {sorted(_KV_KINDS)!r})")

  def get(self, kind, key):
    """Return the JSON blob stored under (kind, key), or None if absent."""
    table = self._require_kind(kind)
    with self._conn_lock:
      row = self._conn.execute(f"SELECT blob FROM {table} WHERE key = ?",
                               (key,)).fetchone()
    if row is None:
      return None
    return json.loads(row[0])

  def set(self, kind, key, blob):
    """Store the JSON-serializable `blob` under (kind, key), replacing
    any existing value."""
    table = self._require_kind(kind)
    with self._write_scope():
      self._conn.execute(
          f"INSERT OR REPLACE INTO {table} (key, blob) VALUES (?, ?)",
          (key, json.dumps(blob)),
      )

  def delete(self, kind, key):
    """Remove the record stored under (kind, key), if any."""
    table = self._require_kind(kind)
    with self._write_scope():
      self._conn.execute(f"DELETE FROM {table} WHERE key = ?", (key,))

  def scan(self, kind):
    """Yield every key stored under `kind`."""
    table = self._require_kind(kind)
    # Rows are materialized inside the lock: the generator stays lazy
    # for the caller, while the cursor cannot outlive the lock window
    # in which the connection is safe to use.
    with self._conn_lock:
      rows = self._conn.execute(f"SELECT blob FROM {table} ORDER BY key").fetchall()
    for (blob,) in rows:
      yield json.loads(blob)

  def kind_size(self, kind):
    """Return the number of records stored under `kind`."""
    table = self._require_kind(kind)
    with self._conn_lock:
      row = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return row[0]

  def set_completed(self, marker):
    """Record that the named pipeline stage/package is complete."""
    with self._write_scope():
      self._conn.execute(
          "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
          (f"completed:{marker}", "1"),
      )

  def is_completed(self, marker):
    """Return True if `marker` was previously recorded complete."""
    with self._conn_lock:
      row = self._conn.execute("SELECT value FROM meta WHERE key = ?",
                               (f"completed:{marker}",)).fetchone()
    return row is not None

  def get_pinned_config(self):
    """Return the pinned config record as a dict, or None if unpinned."""
    with self._conn_lock:
      row = self._conn.execute("SELECT value FROM meta WHERE key = ?",
                               (_PINNED_CONFIG_KEY,)).fetchone()
    if row is None:
      return None
    return json.loads(row[0])

  def pin_config(self, config):
    """Replace the pinned config record with `config` (one JSON dict)."""
    with self._write_scope():
      self._conn.execute(
          "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
          (_PINNED_CONFIG_KEY, json.dumps(config)),
      )

  def _search_text(self, query, language, limit=10):
    """FTS5 search restricted to one language, up to `limit` hits."""
    tokens = re.sub(r"[^\w ]+", " ", query).split()
    if not tokens:
      return []
    # Quote every token so user text can never form FTS5 query syntax:
    # a bare AND/OR/NOT (or NEAR(...)) as a *token* would otherwise
    # either crash the MATCH parse or silently flip semantics
    # ("async NOT await" as-is matches nothing). Embedded quotes are
    # doubled per FTS5 string-literal rules.
    quoted = [f'"{t.replace(chr(34), chr(34) * 2)}"' for t in tokens]
    match_expr = " OR ".join(quoted)
    with self._conn_lock:
      rows = self._conn.execute(
          "SELECT f.symbol_id, bm25(symbols_fts) AS rank FROM symbols_fts f"
          " JOIN symbols s ON s.symbol_id = f.symbol_id"
          " WHERE symbols_fts MATCH ? AND s.language = ?"
          " ORDER BY rank LIMIT ?",
          (match_expr, language, limit),
      ).fetchall()
    return [{"symbol_id": r[0], "score": -r[1]} for r in rows]

  def _search_vector(self, embedding, language, limit=10):
    """Nearest neighbours within one language, up to `limit` hits.

    vec0 cannot filter by language, so over-fetch with a growing K
    and keep only rows of the requested language until `limit` hits
    are filled or the language's symbols are exhausted.
    """
    if limit <= 0:
      return []
    vec_json = json.dumps(embedding)
    with self._conn_lock:
      # vec0's K spans every language, so the growth ceiling is the
      # total embedded-symbol count, not this language's count.
      total_all = self._conn.execute("SELECT COUNT(*) FROM symbols_vec").fetchone()[0]
      hits = []
      k = limit
      while True:
        rows = self._conn.execute(
            "SELECT v.symbol_id, v.distance FROM symbols_vec v"
            " JOIN symbols s ON s.symbol_id = v.symbol_id"
            " WHERE v.embedding MATCH vec_f32(?) AND v.k = ?"
            " AND s.language = ? ORDER BY v.distance",
            (vec_json, k, language),
        ).fetchall()
        hits = [{"symbol_id": r[0], "score": -r[1]} for r in rows[:limit]]
        if len(hits) >= limit or k >= total_all:
          break
        k = min(total_all, k * 2)
    return hits

  def _transaction(self):
    return _ConnectionTransaction(self)

  def close(self):
    """Close the underlying SQLite connection."""
    with self._conn_lock:
      self._conn.close()

  def upsert_symbol(self, symbol, dependencies=(), embedding=None, filestamps=()):
    """One-transaction symbol upsert (KV + FTS + vec + filestamps).

    Writes the KV record (`symbol:<id>`), the FTS5 row, the vec0 row,
    and any filestamp keys in a single SQLite transaction, so a crash
    mid-write can never leave a symbol half-searchable.

    Args:
      symbol: `ExtractedSymbol` record to persist.
      dependencies: callee `symbol_id`s for the dependency table.
      embedding: embedding vector, or None to skip vector indexing.
      filestamps: iterable of `(key, stamp_dict)` KV filestamp records.

    Raises:
      EmbeddingDimensionError: if `embedding` width mismatches `embedding_dimension`.
    """
    record = symbol.to_dict()
    params_desc = "; ".join(str(v) for v in (symbol.parameters_desc or {}).values())
    # `keywords` is indexer-populated (Phase 2/3); tolerate records that
    # predate it. Parameter *names* are never indexed.
    keywords = " ".join(getattr(symbol, "keywords", None) or ())
    with self._write_scope():
      # 1) KV record
      self._conn.execute(
          "INSERT OR REPLACE INTO kv_symbol (key, blob) VALUES (?, ?)",
          (symbol.symbol_id, json.dumps(record)),
      )
      # 2) relational row
      self._conn.execute(
          "INSERT OR REPLACE INTO symbols (symbol_id, package_id, language, "
          "parent_symbol_id, kind, qualified_name, signature, summary, "
          "parameters_desc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
          (symbol.symbol_id, symbol.package_id, symbol.language,
           symbol.parent_symbol_id, symbol.kind, symbol.qualified_name,
           symbol.signature, symbol.summary, params_desc),
      )
      # 3) FTS row (replace semantics: delete + insert)
      self._conn.execute("DELETE FROM symbols_fts WHERE symbol_id = ?",
                         (symbol.symbol_id,))
      self._conn.execute(
          "INSERT INTO symbols_fts (symbol_id, qualified_name, summary, "
          "keywords, parameters_desc) VALUES (?, ?, ?, ?, ?)",
          (symbol.symbol_id, symbol.qualified_name, symbol.summary, keywords,
           params_desc),
      )
      # 4) vec0 row — width must match the store's configured
      # dimension; a mismatch is a typed error (before any DELETE), so
      # the caller can defer the item without corrupting the store.
      if embedding is not None:
        if len(embedding) != self._embedding_dimension:
          raise EmbeddingDimensionError(
              f"{symbol.symbol_id}: embedding width {len(embedding)} does not"
              f" match the store's configured dimension"
              f" ({self._embedding_dimension}); re-embed with the model the"
              " store was built for")
        self._conn.execute("DELETE FROM symbols_vec WHERE symbol_id = ?",
                           (symbol.symbol_id,))
        self._conn.execute(
            "INSERT INTO symbols_vec (symbol_id, embedding)"
            " VALUES (?, vec_f32(?))",
            (symbol.symbol_id, json.dumps(embedding)),
        )
      # 5) filestamps
      for path_key, stamp in filestamps:
        self._conn.execute(
            "INSERT OR REPLACE INTO kv_filestamp (key, blob) VALUES (?, ?)",
            (path_key, json.dumps(stamp)),
        )
      # 6) dependencies
      self._conn.execute("DELETE FROM symbol_dependencies WHERE symbol_id = ?",
                         (symbol.symbol_id,))
      for dep in dependencies:
        self._conn.execute(
            "INSERT OR REPLACE INTO symbol_dependencies"
            " (symbol_id, dependency_id) VALUES (?, ?)",
            (symbol.symbol_id, dep),
        )
    return symbol.symbol_id

  def get_symbol(self, symbol_id):
    """Return the persisted symbol record for `symbol_id`, or None."""
    return self.get("symbol", symbol_id)

  def dependencies(self, symbol_id):
    """Callee ids from the persisted edge table, insertion order kept."""
    with self._conn_lock:
      rows = self._conn.execute(
          "SELECT dependency_id FROM symbol_dependencies"
          " WHERE symbol_id = ? ORDER BY rowid", (symbol_id,)).fetchall()
    return [row[0] for row in rows]

  def put_file(self, package_id, relative_path, text):
    data = text.encode("utf-8")
    blob_hash = hashlib.sha256(data).hexdigest()
    compressed = gzip.compress(data, compresslevel=6)
    with self._write_scope():
      # Insert the content row before its reference in the same write
      # scope, so a crash cannot leave a reference to a missing blob.
      self._conn.execute("INSERT OR IGNORE INTO blob (hash, data) VALUES (?, ?)",
                         (blob_hash, compressed))
      self._conn.execute(
          "INSERT OR REPLACE INTO file_ref"
          " (package_id, relative_path, blob_hash) VALUES (?, ?, ?)",
          (package_id, relative_path, blob_hash))

  def get_file(self, package_id, relative_path):
    with self._conn_lock:
      row = self._conn.execute(
          "SELECT blob.data FROM file_ref"
          " JOIN blob ON blob.hash = file_ref.blob_hash"
          " WHERE file_ref.package_id = ? AND file_ref.relative_path = ?",
          (package_id, relative_path)).fetchone()
    if row is None:
      return None
    try:
      return gzip.decompress(row[0]).decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
      _LOG.warning("Stored source blob for %s:%s is unreadable: %s", package_id,
                   relative_path, error)
      return None

  def _gc_unreferenced_blobs(self):
    self._conn.execute("DELETE FROM blob WHERE hash NOT IN"
                       " (SELECT DISTINCT blob_hash FROM file_ref)")

  def delete_package_files(self, package_id, keep_paths=None):
    with self._write_scope():
      if keep_paths is None:
        cursor = self._conn.execute("DELETE FROM file_ref WHERE package_id = ?",
                                    (package_id,))
      else:
        keep = set(keep_paths)
        rows = self._conn.execute(
            "SELECT relative_path FROM file_ref WHERE package_id = ?",
            (package_id,)).fetchall()
        stale = [row[0] for row in rows if row[0] not in keep]
        for relative_path in stale:
          self._conn.execute(
              "DELETE FROM file_ref"
              " WHERE package_id = ? AND relative_path = ?",
              (package_id, relative_path))
        cursor = None
        removed = len(stale)
      if keep_paths is None:
        removed = cursor.rowcount
      self._gc_unreferenced_blobs()
    return removed

  def delete_symbol(self, symbol_id):
    """Purge a symbol and all dependency edges touching it."""
    with self._write_scope():
      self._conn.execute("DELETE FROM symbols WHERE symbol_id = ?", (symbol_id,))
      self._conn.execute("DELETE FROM symbols_fts WHERE symbol_id = ?", (symbol_id,))
      self._conn.execute("DELETE FROM symbols_vec WHERE symbol_id = ?", (symbol_id,))
      self._conn.execute("DELETE FROM symbol_dependencies WHERE symbol_id = ?",
                         (symbol_id,))
      # Incoming edges from other symbols referencing this one must go
      # too, or stale ids keep feeding summarize/fetch prompts.
      self._conn.execute("DELETE FROM symbol_dependencies WHERE dependency_id = ?",
                         (symbol_id,))
      self._conn.execute("DELETE FROM kv_symbol WHERE key = ?", (symbol_id,))

  def upsert_package(self, package):
    """Upsert a package record under `packages` and `kv_package`."""
    with self._write_scope():
      self._conn.execute(
          "INSERT OR REPLACE INTO packages (package_id, version, language, "
          "origin_type, repo_url, root_folder_name, repo_subpath, "
          "install_spec, extra) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
          (
              package.package_id,
              package.version,
              package.language,
              package.origin_type,
              package.repo_url,
              package.root_folder_name,
              package.repo_subpath,
              (json.dumps(package.install_spec.to_dict())
               if package.install_spec else None),
              "{}",
          ),
      )
      self._conn.execute(
          "INSERT OR REPLACE INTO kv_package (key, blob) VALUES (?, ?)",
          (package.package_id, json.dumps(package.to_dict())),
      )

  def get_package(self, package_id):
    """Return the persisted package record for `package_id`, or None."""
    return self.get("package", package_id)

  def delete_package(self, package_id):
    """Purge a package and everything hanging off it.

    One atomic scope: package row, its symbols (KV + FTS + vec rows and
    the `index:*` side records), the `pkg:<id>:*` bookkeeping keys,
    stored source files, and every dependency edge touching the
    package's symbols.
    """
    with self._write_scope():
      # Edges first, while the symbols table can still enumerate the
      # package's symbol ids: rows from *and* to those symbols must go,
      # or stale ids survive in other packages' dependency lists.
      self._conn.execute(
          "DELETE FROM symbol_dependencies WHERE symbol_id IN"
          " (SELECT symbol_id FROM symbols WHERE package_id = ?)"
          " OR dependency_id IN"
          " (SELECT symbol_id FROM symbols WHERE package_id = ?)",
          (package_id, package_id),
      )
      self._conn.execute(
          "DELETE FROM symbols_fts WHERE symbol_id IN"
          " (SELECT symbol_id FROM symbols WHERE package_id = ?)", (package_id,))
      self._conn.execute(
          "DELETE FROM symbols_vec WHERE symbol_id IN"
          " (SELECT symbol_id FROM symbols WHERE package_id = ?)", (package_id,))
      self._conn.execute(
          "DELETE FROM kv_symbol WHERE key IN"
          " (SELECT symbol_id FROM symbols WHERE package_id = ?)"
          " OR key IN (SELECT ? || symbol_id FROM symbols"
          " WHERE package_id = ?)"
          " OR key LIKE ? ESCAPE '\\'",
          (package_id, package_id, package_id,
           _like_escaped(IndexStore.SYMBOL_NS_PACKAGE + package_id + ":") + "%"),
      )
      self._conn.execute("DELETE FROM symbols WHERE package_id = ?", (package_id,))
      # kv_filestamp keys are `<package_id>:<relative_path>` (pipeline
      # writes them, pipeline.py:374); stale resume state for a deleted
      # package must go with the package.
      self._conn.execute(
          "DELETE FROM kv_filestamp WHERE key LIKE ? ESCAPE '\\'",
          (_like_escaped(package_id + ":") + "%",),
      )
      self.delete_package_files(package_id)
      self._conn.execute("DELETE FROM packages WHERE package_id = ?", (package_id,))
      self._conn.execute("DELETE FROM kv_package WHERE key = ?", (package_id,))


class _ConnectionTransaction:
  """Opt-in transaction scope: commit on exit, rollback on error.

  Non-nestable: opening one while another is active raises. Unscoped
  methods stay on the autocommit path; transactions wrap multi-key
  groups only (e.g. class-after-cluster writes).
  """

  def __init__(self, store):
    self._store = store

  def __enter__(self):
    if self._store._txn_depth > 0:
      raise RuntimeError("Transaction already active (non-nestable)")
    self._store._conn_lock.acquire()
    try:
      self._store._conn.execute("BEGIN IMMEDIATE")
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


#: Scheme registration for the directory-enumeration registry in
#: `base.py` (see `StorageRegistration`).
STORAGE_INTERFACES = (StorageRegistration("sqlite", SQLiteIndexStore),)
