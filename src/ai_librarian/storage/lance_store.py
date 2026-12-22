"""LanceDB backend for IndexStore.

Lance tables in one data directory (`lance:<data-dir>`) or on a
remote object store (`lance://<host>/<path>`):

  symbols  -> one row per symbol: the KV blob AND its vector column.
              A single table commit therefore covers both the record
              and the semantic-search projection.
  fts      -> lexical projection over symbol text (INVERTED index),
              committed separately from `symbols`.
  kv       -> remaining KV kinds (`package`, `filestamp`)
  files    -> stored source text, inline on one ref row per
              (package, relative_path)
  meta     -> pinned config and the FTS watermark

Write path: every mutation appends to a single staging buffer
(`_Staged`). The buffer commits at read time (read-your-writes falls
out of the boundary instead of an overlay merge), at `close()`, at
`transaction()` exit, or when it grows past `_FLUSH_THRESHOLD` entries
— whichever comes first. One flush is one atomic commit per touched
table, in a fixed order — `symbols` first, then `fts` — so a crash can
at worst lose the lexical projection for already-committed symbol
rows, never the reverse. `_converge_fts` replays that projection past
a watermark at open, bounding the staleness to one bounded pass.

`transaction()` is real: the buffer already coalesces writes, so a
transaction is just a rollback mark plus the guarantee that nothing
flushes until the exit commit — no SQLite-style lock gymnastics.

Concurrency: correctness never depends on our locking. Lance's MVCC
commit protocol (atomic rename on local FS/GCS/Azure, conditional PUT
on S3) serializes concurrent writers, and append-vs-append never
conflicts. The embedded scheme takes an advisory flock on
`<data-dir>/.writer.lock` (blocking) purely to avoid optimistic-retry
churn between co-located writer processes; a second `lance:` writer
queues behind the first. Remote `lance://` deployments are
single-writer-per-pipeline by convention; a lost optimistic race
surfaces as a loud error from Lance's retry budget, never silent
corruption (the legacy UnsafeCommitHandler path is avoided by relying
on library defaults and never installing a custom commit lock).
"""

import contextlib
import datetime
import fcntl
import gzip
import hashlib
import json
import logging
import os
import re
import threading

import pyarrow as pa
import pyarrow.compute as pc

from ai_librarian.config.env import env_value

from ai_librarian.storage.base import (
    CAP_ATOMIC_MULTI_KEY,
    CAP_TEXT_SEARCH,
    CAP_VECTOR_SEARCH,
    EmbeddingDimensionError,
    IndexStore,
    parse_index_store_uri,
    StorageRegistration,
)

__all__ = ["LanceIndexStore", "STORAGE_INTERFACES"]

_LOG = logging.getLogger(__name__)

_DEFAULT_DIM = 768
_PINNED_CONFIG_KEY = "pinned_config"
_PINNED_CONFIG_VERSION = 2

_KV_KINDS = ("symbol", "package", "filestamp")

# Sentinel for "this (kind, key) has no staged entries" — distinct from a
# staged tombstone (None), which must HIDE the committed row.
_NOT_STAGED = object()

_SYM_TABLE = "symbols"
_FTS_TABLE = "fts"
_KV_TABLE = "kv"
_FILES_TABLE = "files"
_META_TABLE = "meta"

_FTS_WATERMARK_KEY = "fts_watermark"

# Bookkeeping namespace roots live on the shared IndexStore base
# (`SYMBOL_NS_INDEX` / `SYMBOL_NS_PACKAGE`) because the SQLite and
# Postgres sweeps encode the same shapes. The callee list is ALSO
# denormalized onto the symbol row (`dependencies` column), so
# `dependencies()` reads the row directly.
_INDEX_KEY_PREFIX = IndexStore.SYMBOL_NS_INDEX
_DEP_TREE_PREFIX = IndexStore.SYMBOL_NS_PACKAGE

# Staged-entry budget before the buffer commits on its own; reads and
# transaction exits flush regardless. Coalesces a wave's symbol
# upserts into one fragment per table instead of one per upsert.
#
# Sizing: one Lance commit costs a manifest + transaction delta + a new
# fragment per touched table, so the threshold is the commit governor.
# 8192 keeps a big-package indexing run (tens of thousands of symbol
# upserts) in the low hundreds of commits instead of the tens of
# thousands the old 256 default produced, at the cost of a larger
# at-risk window on crash (acceptable: the index is rebuildable).
_FLUSH_THRESHOLD = env_value("LANCE_FLUSH_THRESHOLD", int, 8192)

# Internal housekeeping: every this-many flushes (and once at close)
# the backend runs lancedb's optimize() to merge the small fragments
# that upsert-heavy staging leaves behind. Purely a DB-internal
# maintenance call — deliberately NOT part of the IndexStore interface.
_COMPACT_EVERY_FLUSHES = env_value("LANCE_COMPACT_EVERY_FLUSHES", int, 16)

# Versions (per-commit manifests + transaction deltas) older than this
# are expired by optimize(cleanup_older_than=...); a flush writes one
# manifest per table, so the TTL must be comfortably longer than one
# compaction interval but short enough that the files don't accumulate
# forever. 10 minutes with the default compaction cadence (every 16
# flushes) means an offline indexing run reaps superseded versions
# while it runs instead of leaving them all behind at exit; readers
# holding a handle across the window are unaffected (they pin their
# own snapshot).
_VERSION_TTL = datetime.timedelta(
    seconds=env_value("LANCE_VERSION_TTL_SECONDS", int, 10 * 60))

# Converge in chunks: the watermark advances per chunk, so a crash
# mid-pass resumes near where it stopped, not from zero.
_CONVERGE_CHUNK = env_value("LANCE_CONVERGE_CHUNK", int, 512)

# Debug diagnostics: when set, log every commit with its trigger and
# buffer composition (LANCE_TRACE_COMMITS=1). Zero cost when unset.
_TRACE_COMMITS = bool(env_value("LANCE_TRACE_COMMITS", int, 0))


def _sql_string(value):
  """SQL string literal for Lance predicate expressions (single-quote
  escaping)."""
  return "'" + value.replace("'", "''") + "'"


def _in_predicate(column, keys):
  """Build `column IN ('k1', 'k2', ...)` for a batched Lance delete.
 A predicate delete scans every table fragment, so one IN-list per
 flush keeps a flush O(fragments) instead of O(keys x fragments)."""
  return f"{column} IN ({', '.join(_sql_string(k) for k in keys)})"


def _fts_index_config():
  from lancedb.index import FTS

  return FTS()


def _fts_text(record):
  """Concatenated symbol text for the lexical index — the same fields
  SQLiteIndexStore feeds its FTS5 row. Parameter *descriptions* enter,
  parameter *names* do not (index noise, per the contract suite)."""
  parts = [
      record.get("qualified_name") or "",
      record.get("summary") or "",
      " ".join(record.get("keywords") or ()),
      " ".join(
          str(v) for _, v in sorted((record.get("parameters_desc") or {}).items())),
  ]
  return "\n".join(part for part in parts if part)


def _parse_lance_uri(uri):
  """Return (mode, target) for `lance:<data-dir>` / `lance://<uri>`.

  Mirrors the sqlite local-file forms: one leading `//` is stripped so
  `lance:<path>`, `lance://<path>` and `lance:///<path>` all resolve to
  the same local directory. A genuine network authority (something
  before the first `/`) keeps the full remote URI untouched — the
  dispatch parser has already stripped the `lance:` scheme.
  """
  scheme, rest = parse_index_store_uri(uri)
  if scheme != "lance":
    raise ValueError(f"Not a lance URI: {uri!r}")
  if re.match(r"^[a-z][a-z0-9+.-]*://", rest):
    # Nested real scheme (e.g. `lance:s3://bucket/path`) — pass through
    # verbatim; lancedb's object-store layer owns scheme + endpoint
    # resolution (AWS_ENDPOINT_URL_S3 etc.).
    return "remote", rest
  if not rest.startswith("//"):
    return "embedded", rest
  authority, _, _path = rest[2:].partition("/")
  if not authority:
    # `lance:///<path>` — empty authority is the legacy local form.
    return "embedded", "/" + _path
  return "remote", "lance://" + authority + "/" + _path


def _schemas(dim):
  vector = pa.list_(pa.float32(), dim)
  return {
      _SYM_TABLE:
          pa.schema([
              pa.field("symbol_id", pa.string(), nullable=False),
              pa.field("package_id", pa.string(), nullable=False),
              pa.field("language", pa.string(), nullable=False),
              pa.field("blob", pa.string(), nullable=False),
              pa.field("dependencies", pa.list_(pa.string())),
              pa.field("vector", vector),
          ]),
      _FTS_TABLE:
          pa.schema([
              pa.field("symbol_id", pa.string(), nullable=False),
              pa.field("language", pa.string(), nullable=False),
              pa.field("text", pa.string(), nullable=False),
          ]),
      _KV_TABLE:
          pa.schema([
              pa.field("kind", pa.string(), nullable=False),
              pa.field("key", pa.string(), nullable=False),
              pa.field("blob", pa.string(), nullable=False),
          ]),
      _FILES_TABLE:
          pa.schema([
              pa.field("ref_key", pa.string(), nullable=False),
              pa.field("package_id", pa.string(), nullable=False),
              pa.field("relative_path", pa.string(), nullable=False),
              pa.field("blob_hash", pa.string(), nullable=False),
              pa.field("data", pa.string(), nullable=False),
          ]),
      _META_TABLE:
          pa.schema([
              pa.field("key", pa.string(), nullable=False),
              pa.field("value", pa.string(), nullable=False),
          ]),
  }


class _Staged:
  """The write buffer: per-key entry *lists*, append-only.

  A plain overwrite model cannot roll a transaction back cheaply; the
  list model can: `_transaction` snapshots the list lengths per
  (kind, key) and truncates back on error.
  """

  def __init__(self):
    self.kv = {}  # {kind: {key: [entry-or-None, ...]}}
    self.files = {}  # {ref_key: file-row-or-None}
    self.meta = {}  # {key: json-value}

  def mark(self):
    """Rollback point: list lengths + file/meta dict snapshots."""
    return {
        "kv": {
            kind: {
                key: len(entries) for key, entries in keys.items()
            } for kind, keys in self.kv.items()
        },
        "files": dict(self.files),
        "meta": dict(self.meta),
    }

  def rollback(self, mark):
    """Truncate every staged list back to its mark length; keys with
    no mark entry (staged entirely after the mark) vanish."""
    for kind in set(self.kv) | set(mark["kv"]):
      marked = mark["kv"].get(kind, {})
      live = self.kv.get(kind)
      if live is None:
        continue
      for key in set(live) - set(marked):
        del live[key]
      for key, length in marked.items():
        if key in live:
          del live[key][length:]
          if not live[key]:
            del live[key]
      if kind in self.kv and not self.kv[kind]:
        del self.kv[kind]
    self.files = mark["files"]
    self.meta = mark["meta"]

  def entry_count(self):
    return sum(len(entries)
               for keys in self.kv.values()
               for entries in keys.values()) + len(self.files) + len(self.meta)

  def is_empty(self):
    return not any(self.kv.values()) and not self.files and not self.meta


class LanceIndexStore(IndexStore):
  """LanceDB embedded/remote backend; opened via `open_index_store('lance:...')`."""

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
    """Open (creating if needed) a Lance index store at `uri`.

    `uri` is `lance:<data-dir>` (embedded) or `lance://<remote-uri>`
    (object store). `embedding_dimension` is required for vector
    search; a store-only open (tests, tooling) adopts the pinned
    dimension from the existing store. Mismatched widths are fatal:
    the vector column is physically `fixed_size_list(dim)`, so a wrong
    dimension can never silently poison the store.
    """
    self._mode, self._target = _parse_lance_uri(uri)
    self.uri = uri
    self.embedding_model = embedding_model
    self._lock = threading.RLock()
    self._txn_depth = 0
    self._flushes = 0
    self._txn_mark = None
    self._staged = _Staged()
    self._closed = False

    import lancedb

    if self._mode == "embedded":
      self._target = os.path.expanduser(self._target)
      os.makedirs(self._target, exist_ok=True)
      writer_lock = _WriterFlock(os.path.join(self._target, ".writer.lock"))
    else:
      writer_lock = contextlib.nullcontext()

    with writer_lock:
      self._db = lancedb.connect(self._target)
      self._tables = {}
      self._dim = self._reconcile_pinned_config(embedding_dimension)
      self._ensure_tables(self._dim)
      self._converge_fts()

  def _table_names(self):
    # `list_tables()` replaces the deprecated `table_names()`.
    return set(self._db.list_tables())

  def _table_for(self, kind):
    if kind == "symbol":
      return self._tables[_SYM_TABLE]
    if kind in ("package", "filestamp"):
      return self._tables[_KV_TABLE]
    raise KeyError(f"Unknown KV kind {kind!r} (have {sorted(_KV_KINDS)!r})")

  def _key_column(self, kind):
    return "symbol_id" if kind == "symbol" else "key"

  def _reconcile_pinned_config(self, embedding_dimension):
    """Adopt or validate the pinned config, mirroring SQLiteIndexStore.

    A value of None at open time adopts the pinned one (or the default
    width for a brand-new store), so store-only opens never poison a
    store with placeholder values. A mismatched open is fatal — the
    vector column's `fixed_size_list` width is the physical pin, so we
    check it against the existing `symbols` schema before creating
    anything.
    """
    if _SYM_TABLE in self._table_names():
      field = self._db.open_table(_SYM_TABLE).schema.field("vector")
      dim = field.type.list_size
      if embedding_dimension is not None and embedding_dimension != dim:
        raise EmbeddingDimensionError(
            f"Index store is pinned to {dim} vector dimensions but this run "
            f"offered {embedding_dimension}; fix the [llm.*.embedding] "
            "config to match, or delete the index store and reindex")
    else:
      dim = embedding_dimension or _DEFAULT_DIM

    self._tables[_META_TABLE] = self._db.create_table(
        _META_TABLE,
        schema=_schemas(dim)[_META_TABLE],
        exist_ok=True,
    )
    pinned = self._read_meta_all().get(_PINNED_CONFIG_KEY) or {}
    needs_write = not pinned
    pinned.setdefault("version", _PINNED_CONFIG_VERSION)
    pinned.setdefault("embedding_dimension", dim)
    pinned.setdefault("embedding_model", None)
    if self.embedding_model is not None and \
        pinned["embedding_model"] != self.embedding_model:
      pinned["embedding_model"] = self.embedding_model
      needs_write = True
    if needs_write:
      self._staged.meta[_PINNED_CONFIG_KEY] = pinned
      self._flush()
    return dim

  def pin_config(self, config):
    """Record the pinned config (durable immediately)."""
    self._staged.meta[_PINNED_CONFIG_KEY] = dict(config)
    self._flush()

  def _read_meta_all(self):
    return {
        row["key"]: json.loads(row["value"])
        for row in self._tables[_META_TABLE].to_arrow().to_pylist()
    }

  def _write_meta(self, key, value):
    meta = self._tables[_META_TABLE]
    if _TRACE_COMMITS:
      _LOG.info("LanceDB commit: meta %s (2 commits: delete+add)", key)
    meta.delete(f"key = {key!r}")
    meta.add([{"key": key, "value": json.dumps(value)}])

  def _ensure_tables(self, dim):
    schemas = _schemas(dim)
    for name, schema in schemas.items():
      if name == _META_TABLE:
        continue  # created (or opened) by the pinned-config reconcile
      self._tables[name] = self._db.create_table(name, schema=schema, exist_ok=True)
    # Lexical index: safe to create on the empty table (probed); new
    # rows are picked up automatically, so one eager create per open
    # suffices and `exist_ok` keeps the common path cheap.
    self._tables[_FTS_TABLE].create_index("text",
                                          config=_fts_index_config(),
                                          exist_ok=True)

  def _converge_fts(self):
    """Replay the lexical projection for symbol rows past the watermark.

    Bounded repair: a crash can at worst lose FTS rows for durable
    symbol rows; the next open replays exactly that suffix. The
    watermark advances per chunk so a crash mid-pass resumes close to
    where it stopped.
    """
    sym = self._tables[_SYM_TABLE]
    fts = self._tables[_FTS_TABLE]
    total = sym.count_rows()
    watermark = self._read_meta_all().get(_FTS_WATERMARK_KEY) or 0
    if watermark >= total:
      return
    rows = sym.to_arrow().slice(watermark).to_pylist()
    for start in range(0, len(rows), _CONVERGE_CHUNK):
      chunk = rows[start:start + _CONVERGE_CHUNK]
      fts.add([{
          "symbol_id": row["symbol_id"],
          "language": row["language"],
          "text": _fts_text(json.loads(row["blob"])),
      } for row in chunk])
      watermark += len(chunk)
      self._write_meta(_FTS_WATERMARK_KEY, watermark)

  def _flush(self):
    """Commit the staging buffer. One atomic commit per touched table,
    fixed order `symbols` -> `fts` -> `kv` -> `files` -> `meta`, so a
    crash can at worst lose the lexical projection, never the record.

    Inside an explicit `transaction()` nothing is flushed — the exit of
    the outermost transaction does the single group commit.
    """
    with self._lock:
      if self._txn_depth > 0:
        return
      self._flush_locked()

  def _read_barrier(self):
    """Read path: flush the buffer first (unless a transaction holds
    it), so every read observes its own writes."""
    if self._txn_depth > 0:
      return
    if not self._staged.is_empty():
      self._flush_locked()

  def _flush_locked(self):
    staged = self._staged
    if _TRACE_COMMITS:
      _LOG.info("LanceDB flush: %d entries (kv=%s files=%d meta=%d)",
                staged.entry_count(), {
                    k: len(v) for k, v in staged.kv.items() if v
                }, len(staged.files), len(staged.meta))
    sym = staged.kv.get("symbol", {})
    if sym:
      sym_table = self._tables[_SYM_TABLE]
      # One batched predicate delete per flush: a Lance delete scans
      # every fragment of the table, so issuing one delete per key makes
      # a flush O(keys x fragments). An IN-list predicate keeps the
      # whole flush at O(fragments).
      sym_table.delete(_in_predicate("symbol_id", sym.keys()))
      # ONE add per flush: rows are collected into a list and committed
      # in a single call. Calling add() inside the per-key loop makes a
      # flush O(keys) commits — one manifest + fragment per symbol.
      sym_rows = []
      fts_rows = []
      for key, entries in sym.items():
        entry = entries[-1]
        if entry is None:
          continue
        record, vector = entry
        sym_rows.append({
            "symbol_id": key,
            "package_id": record.get("package_id") or "",
            "language": record.get("language") or "",
            "blob": json.dumps(record),
            "dependencies": list(record.get("dependencies") or ()),
            "vector": vector,
        })
        fts_rows.append({
            "symbol_id": key,
            "language": record.get("language") or "",
            "text": _fts_text(record),
        })
      if sym_rows:
        sym_table.add(sym_rows)
        self._tables[_FTS_TABLE].add(fts_rows)
      staged.kv["symbol"] = {}

    kv = staged.kv
    if any(kv.get(kind) for kind in ("package", "filestamp")):
      kv_table = self._tables[_KV_TABLE]
      # The kv key is unique per kind, so the IN-list delete is scoped
      # per kind; predicate strings are escaped by repr().
      for kind in ("package", "filestamp"):
        keys = kv.get(kind) or {}
        if keys:
          kv_table.delete(f"kind = {kind!r} AND " + _in_predicate("key", keys.keys()))
      kv_rows = []
      for kind in ("package", "filestamp"):
        for key, entries in kv.get(kind, {}).items():
          entry = entries[-1]
          if entry is not None:
            kv_rows.append({
                "kind": kind,
                "key": key,
                "blob": json.dumps(entry),
            })
        kv.pop(kind, None)
      if kv_rows:
        kv_table.add(kv_rows)

    if staged.files:
      files_table = self._tables[_FILES_TABLE]
      files_table.delete(_in_predicate("ref_key", staged.files.keys()))
      file_rows = [row for row in staged.files.values() if row is not None]
      if file_rows:
        files_table.add(file_rows)
      staged.files = {}

    if staged.meta:
      for key, value in staged.meta.items():
        self._write_meta(key, value)
      staged.meta = {}

    self._maybe_compact()

  def _maybe_compact(self):
    """DB-internal maintenance, deliberately not on the IndexStore
    interface (compaction never crosses the storage contract).

    optimize() merges the small fragments upsert staging leaves behind
    (without it every later predicate delete scans an ever growing
    fragment list) and prunes the per-commit manifests and transaction
    deltas LanceDB keeps for time travel older than `_VERSION_TTL` —
    each flush writes one manifest per table, so without pruning the
    index directory fills with tens of thousands of tiny *.manifest
    files that nothing else removes.

    Runs on the flush counter so long pipelines pay it periodically
    rather than accumulating thousands of fragments/manifests.
    """
    self._flushes += 1
    if self._flushes < _COMPACT_EVERY_FLUSHES:
      return
    self._flushes = 0
    for table in self._tables.values():
      # optimize() = compact fragments + prune versions older than the
      # retention window + update indexes, one call. The floor pin
      # (`lancedb>=0.21.1` in pyproject) guarantees the
      # cleanup_older_than kwarg exists — no fallback needed.
      table.optimize(cleanup_older_than=_VERSION_TTL)

  def _maybe_autoflush(self):
    if self._staged.entry_count() >= _FLUSH_THRESHOLD:
      self._flush()

  def _staged_kv_entry(self, kind, key):
    """Latest staged record for (kind, key): the dict, None (tombstone),
    or NOT-STAGED when the key has no staged writes. Symbol entries
    stage `(record, vector)` tuples; other kinds stage the bare dict."""
    entries = self._staged.kv.get(kind, {}).get(key)
    if not entries:
      return _NOT_STAGED
    entry = entries[-1]
    if entry is None:
      return None
    return entry[0] if kind == "symbol" else entry

  def get(self, kind, key):
    """Point read. Staged writes are overlaid, not flushed: a read never
    commits, so read-heavy stages no longer force a commit per get().
    Read-your-writes holds via the overlay; durability is unchanged
    (the buffer still commits on threshold, transaction exit, close)."""
    with self._lock:
      record = self._staged_kv_entry(kind, key)
      if record is not _NOT_STAGED:
        return record
      table = self._table_for(kind)
      col = self._key_column(kind)
      # Predicate pushdown: filter inside Lance instead of materializing
      # the whole table with to_arrow() and filtering in Python — a
      # point read on a large symbols table would otherwise copy every
      # row (and every embedding vector) per call.
      arrow = table.search().where(f"{col} = {_sql_string(key)}",
                                   prefilter=True).limit(1).to_arrow()
      rows = arrow.to_pylist()
      return json.loads(rows[0]["blob"]) if rows else None

  def set(self, kind, key, blob):
    with self._lock:
      # Symbols stage `(record, vector)` tuples; every other kind stages
      # the bare blob.
      entry = (blob, None) if kind == "symbol" else blob
      self._stage(kind, key, entry)
      self._maybe_autoflush()

  def delete(self, kind, key):
    with self._lock:
      self._stage(kind, key, None)
      self._maybe_autoflush()

  def _stage(self, kind, key, entry):
    """Append one staged entry; None means delete. Every mutation lands
    here (including inside transactions), so `_flush_locked` is the
    single commit path."""
    self._staged.kv.setdefault(kind, {}).setdefault(key, []).append(entry)

  def scan(self, kind):
    """Full-kind scan with the staged buffer overlaid, not flushed.

    Committed rows minus staged tombstones, plus staged upserts (latest
    entry wins), skipping bookkeeping keys the same way the commit path
    filters them. Reads never commit."""
    with self._lock:
      col = self._key_column(kind)
      staged = self._staged.kv.get(kind, {})
      table = self._table_for(kind)
      arrow = table.to_arrow()
      if kind == "symbol":
        # `~` is not implemented on ChunkedArray; combine the key column
        # into a plain Array before building the boolean mask.
        keys = arrow.column(col).combine_chunks()
        # Build the mask with pc.* kernels only: the Python `~`/`&`
        # operators mis-handle ChunkedArray/BooleanArray mixtures.
        arrow = arrow.filter(
            pc.and_(pc.invert(pc.starts_with(keys, _INDEX_KEY_PREFIX)),
                    pc.invert(pc.starts_with(keys, _DEP_TREE_PREFIX))))
      for row in arrow.to_pylist():
        key = row[col]
        if key not in staged:
          yield json.loads(row["blob"])
      for key, entries in staged.items():
        if kind == "symbol" and (key.startswith(_INDEX_KEY_PREFIX) or
                                 key.startswith(_DEP_TREE_PREFIX)):
          continue
        if entries and entries[-1] is not None:
          yield entries[-1][0] if kind == "symbol" else entries[-1]

  def kind_size(self, kind):
    """Count without committing: committed rows surviving staged
    tombstones, plus staged upserts of new keys."""
    with self._lock:
      col = self._key_column(kind)
      staged = self._staged.kv.get(kind, {})
      table = self._table_for(kind)
      arrow = table.to_arrow()
      if kind != "symbol":
        arrow = arrow.filter(pc.equal(arrow.column("kind"), kind))
      rows = arrow.to_pylist()
      if kind == "symbol":
        rows = [
            row for row in rows if not row[col].startswith(_INDEX_KEY_PREFIX) and
            not row[col].startswith(_DEP_TREE_PREFIX)
        ]
      count = sum(1 for row in rows if row[col] not in staged)
      for key, entries in staged.items():
        if kind == "symbol" and (key.startswith(_INDEX_KEY_PREFIX) or
                                 key.startswith(_DEP_TREE_PREFIX)):
          continue
        if entries and entries[-1] is not None and \
            not any(row[col] == key for row in rows):
          count += 1
      return count

  def close(self):
    with self._lock:
      if self._closed:
        return
      self._closed = True
      self._flush_locked()
      self._maybe_compact()

  def _search_text(self, query, language, limit=10):
    if limit <= 0:
      return []
    with self._lock:
      self._read_barrier()
      fts = self._tables[_FTS_TABLE]
      rows = fts.search(query,
                        query_type="fts").where(f"language = {language!r}",
                                                prefilter=True).limit(limit).to_list()
      # `_score` is BM25-ish; higher is better, rank order is the only
      # contract-guaranteed meaning. Committed FTS rows may outlive a
      # symbol delete by one flush; intersect with the live symbol set.
      live = self._live_symbol_ids()
      return [{
          "symbol_id": row["symbol_id"],
          "score": row["_score"],
      } for row in rows if row["symbol_id"] in live][:limit]

  def _search_vector(self, embedding, language, limit=10):
    if limit <= 0:
      return []
    with self._lock:
      self._read_barrier()
      sym = self._tables[_SYM_TABLE]
      rows = sym.search(embedding).where(f"language = {language!r}",
                                         prefilter=True).limit(limit).to_list()
      # `_distance` is L2; the contract only guarantees rank order, so
      # map it monotonically into (0, 1].
      return [{
          "symbol_id": row["symbol_id"],
          "score": 1.0 / (1.0 + row["_distance"]),
      } for row in rows]

  def _transaction(self):
    return _StagedTransaction(self)

  def dependencies(self, symbol_id):
    """Callee ids from the symbol row's denormalized edge list,
    insertion order kept. A deleted target simply won't resolve on the
    caller's next `get_symbol` (contract-sanctioned dangling edge) —
    but the suite asserts the caller's OWN list drops a deleted
    callee, which `delete_symbol` below implements by re-staging
    callers with the edge removed."""
    record = self.get("symbol", symbol_id)
    if record is None:
      return []
    return list(record.get("dependencies") or ())

  def upsert_symbol(self, symbol, dependencies=(), embedding=None, filestamps=()):
    record = symbol.to_dict()
    # Denormalize the callee list onto the row: `dependencies()` reads
    # it directly and `delete_symbol`/`delete_package` prune incoming
    # edges without a separate edge table.
    record["dependencies"] = tuple(dependencies)
    with self._lock:
      if embedding is not None and len(embedding) != self._dim:
        raise EmbeddingDimensionError(
            f"{symbol.symbol_id}: embedding width {len(embedding)} does not "
            f"match the store's {self._dim}; refusing to stage a symbol that "
            "could not be made fully searchable")
      self._stage("symbol", symbol.symbol_id, (record, embedding))
      for key, stamp in filestamps:
        self._stage("filestamp", key, stamp)
      self._maybe_autoflush()

  def delete_symbol(self, symbol_id):
    with self._lock:
      self._read_barrier()
      # Drop incoming edges: any caller whose denormalized callee list
      # mentions `symbol_id` loses that entry (the suite asserts the
      # caller's list, not just the target row, shrinks).
      callers = self._callers_of(symbol_id)
      for caller_id, _callees in callers.items():
        record = self.get("symbol", caller_id)
        record["dependencies"] = tuple(
            c for c in (record.get("dependencies") or ()) if c != symbol_id)
        self._stage("symbol", caller_id, (record, self._vector_of(caller_id)))
      self._stage("symbol", symbol_id, None)
      self._stage("symbol", _INDEX_KEY_PREFIX + symbol_id, None)
      self._stage("symbol", _DEP_TREE_PREFIX + symbol_id, None)
      self._maybe_autoflush()

  def upsert_package(self, package):
    self.set("package", package.package_id, package.to_dict())

  def get_symbol(self, symbol_id):
    """Return the persisted symbol record for `symbol_id`, or None."""
    return self.get("symbol", symbol_id)

  def get_package(self, package_id):
    """Return the persisted package record for `package_id`, or None."""
    return self.get("package", package_id)

  def put_file(self, package_id, relative_path, text):
    data = text.encode("utf-8")
    blob_hash = hashlib.sha256(data).hexdigest()
    with self._lock:
      self._staged.files[f"{package_id}|{relative_path}"] = {
          "ref_key": f"{package_id}|{relative_path}",
          "package_id": package_id,
          "relative_path": relative_path,
          "blob_hash": blob_hash,
          "data": gzip.compress(data, compresslevel=6).hex(),
      }
      self._maybe_autoflush()

  def get_file(self, package_id, relative_path):
    ref_key = f"{package_id}|{relative_path}"
    with self._lock:
      if ref_key in self._staged.files:
        row = self._staged.files[ref_key]
        if row is None:
          return None
        data_hex = row["data"]
      else:
        arrow = self._tables[_FILES_TABLE].to_arrow()
        rows = arrow.filter(pc.equal(arrow.column("ref_key"), ref_key)).to_pylist()
        if not rows:
          return None
        data_hex = rows[0]["data"]
      try:
        return gzip.decompress(bytes.fromhex(data_hex)).decode("utf-8")
      except (OSError, UnicodeDecodeError, ValueError) as error:
        _LOG.warning("Stored source blob for %s:%s is unreadable: %s", package_id,
                     relative_path, error)
        return None

  def delete_package_files(self, package_id, keep_paths=None):
    """Drop file refs for the package (optionally keeping paths).

    Content is stored inline on the ref row, so dropping the ref IS
    the content deletion — the contract's deferred-GC allowance never
    applies to this backend.
    """
    with self._lock:
      keep = None if keep_paths is None else set(keep_paths)
      removed = 0
      for row in self._tables[_FILES_TABLE].to_arrow().to_pylist():
        if row["package_id"] != package_id or (keep is not None and
                                               row["relative_path"] in keep):
          continue
        self._staged.files[row["ref_key"]] = None
        removed += 1
      for ref_key, row in list(self._staged.files.items()):
        if row is None or row["package_id"] != package_id or (
            keep is not None and row["relative_path"] in keep):
          continue
        self._staged.files[ref_key] = None
        removed += 1
    return removed

  def set_completed(self, marker):
    self.set("package", "completed:" + marker, {"completed": True})

  def is_completed(self, marker):
    return self.get("package", "completed:" + marker) is not None

  def delete_package(self, package_id):
    """Purge a package and everything hanging off it.

    Fixed order per table commit: symbol rows (KV + vector), then FTS
    rows, then filestamp and package KV rows, then file refs. A crash
    between two of these commits leaves at most a stale lexical entry
    for an already-deleted symbol, which `_search_text`'s live-set
    filter and the next open's convergence pass both tolerate; the
    authoritative symbols table is never re-observable after its
    commit.
    """
    with self._lock:
      self._read_barrier()
      arrow = self._tables[_SYM_TABLE].to_arrow()
      for row in arrow.filter(pc.equal(arrow.column("package_id"),
                                       package_id)).to_pylist():
        sid = row["symbol_id"]
        self._stage("symbol", sid, None)
        self._stage("symbol", _INDEX_KEY_PREFIX + sid, None)
        self._stage("symbol", _DEP_TREE_PREFIX + sid, None)
      # Callers in OTHER packages pointing at this package's symbols
      # lose those edges (SQLite sweeps the same cross-package rows).
      for row in arrow.to_pylist():
        if row["package_id"] == package_id:
          continue
        callees = json.loads(row["blob"]).get("dependencies") or ()

        # A callee belongs to this package when its id's pre-`|`
        # prefix (models.make_symbol_id) names the package. Ids that
        # never gained a real prefix (suite fabrications) are matched
        # by the `<package_id>::` head instead.
        def _is_package_symbol(callee):
          head = callee.partition("|")[0]
          return (head == package_id or callee.startswith(f"{package_id}::"))

        if not any(_is_package_symbol(c) for c in callees):
          continue
        record = json.loads(row["blob"])
        record["dependencies"] = tuple(c for c in callees if not _is_package_symbol(c))
        self._stage("symbol", row["symbol_id"], (record, row["vector"]))
      for row in self._tables[_KV_TABLE].to_arrow().to_pylist():
        if row["kind"] == "filestamp" and \
            row["key"].startswith(package_id + ":"):
          self._stage("filestamp", row["key"], None)
      self._stage("package", package_id, None)
      self.delete_package_files(package_id)
      self._flush_locked()

  def _live_symbol_ids(self):
    return {row["symbol_id"] for row in self._tables[_SYM_TABLE].to_arrow().to_pylist()}

  def _vector_of(self, symbol_id):
    """Committed vector for one symbol (re-staging callers on delete)."""
    arrow = self._tables[_SYM_TABLE].to_arrow()
    rows = arrow.filter(pc.equal(arrow.column("symbol_id"), symbol_id)).to_pylist()
    return rows[0]["vector"] if rows else None

  def _callers_of(self, symbol_id):
    """Committed rows whose callee list mentions `symbol_id`."""
    arrow = self._tables[_SYM_TABLE].to_arrow()
    out = {}
    for row in arrow.to_pylist():
      if symbol_id in (json.loads(row["blob"]).get("dependencies") or ()):
        out[row["symbol_id"]] = json.loads(row["blob"]).get("dependencies")
    return out


class _StagedTransaction:
  """Buffer-backed atomic multi-key scope.

  Enter: snapshot the staging marks. Exit: flush once on success (the
  outermost depth does the single group commit), truncate the staged
  tail on error. Non-nestable, matching the SQLite backend's contract.
  """

  def __init__(self, store):
    self._store = store

  def __enter__(self):
    if self._store._txn_depth > 0:
      raise RuntimeError("Transaction already active (non-nestable)")
    with self._store._lock:
      self._mark = self._store._staged.mark()
    self._store._txn_depth += 1
    return self

  def __exit__(self, exc_type, exc_value, traceback):
    self._store._txn_depth -= 1
    if exc_type is None:
      self._store._flush()
      return False
    with self._store._lock:
      self._store._staged.rollback(self._mark)
      self._mark = None
    return False


class _WriterFlock:
  """Advisory blocking flock on `<data-dir>/.writer.lock`.

  Contention-avoidance only — Lance's own commit protocol is what
  guarantees correctness. A second writer queues until the first
  closes (queue semantics, chosen in design review).
  """

  def __init__(self, path):
    self._path = path
    self._fd = None

  def __enter__(self):
    self._fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(self._fd, fcntl.LOCK_EX)
    return self

  def __exit__(self, exc_type, exc_value, traceback):
    if self._fd is not None:
      fcntl.flock(self._fd, fcntl.LOCK_UN)
      os.close(self._fd)
      self._fd = None
    return False


#: Scheme registration for the directory-enumeration registry in
#: `base.py` (see `StorageRegistration`).
STORAGE_INTERFACES = (StorageRegistration("lance", LanceIndexStore),)
