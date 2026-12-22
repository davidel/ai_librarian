"""IndexStore: the single seam between persistence and consumers.

The core interface is KV-shaped: consumers pass opaque keys and JSON
blobs. Backends are selected by the `index_store_uri` scheme (`sqlite:`
in v1); unsupported operations raise `UnsupportedCapabilityError`.

Two capability-guarded extensions sit on top of the KV core: search
(`search_text`/`search_vector`, guarded by `CAP_TEXT_SEARCH` /
`CAP_VECTOR_SEARCH`) and atomic multi-key transactions (`transaction()`,
guarded by `CAP_ATOMIC_MULTI_KEY`). Backends declare what they support
in `CAPABILITIES`; the public wrappers check the flag and route to the
`_<method>` implementation or raise `UnsupportedCapabilityError`.
"""

import contextlib
import importlib
import os
from collections import namedtuple

__all__ = [
    "CAP_ATOMIC_MULTI_KEY",
    "CAP_EVENTUAL_SEARCH",
    "CAP_TEXT_SEARCH",
    "CAP_VECTOR_SEARCH",
    "Capability",
    "EmbeddingDimensionError",
    "IndexStore",
    "StorageRegistration",
    "UnsupportedCapabilityError",
    "open_index_store",
    "parse_index_store_uri",
]

CAP_TEXT_SEARCH = "text_search"
CAP_VECTOR_SEARCH = "vector_search"
CAP_ATOMIC_MULTI_KEY = "atomic_multi_key"
CAP_EVENTUAL_SEARCH = "eventual_search"


class Capability:
  """Capability flag values declared by an IndexStore backend.

  Backends list the optional features they support in `CAPABILITIES`.
  Consumers check `CAP_FEATURE in store.CAPABILITIES` before calling
  the corresponding method; unsupported calls raise
  `UnsupportedCapabilityError`.
  """
  TEXT_SEARCH = CAP_TEXT_SEARCH
  VECTOR_SEARCH = CAP_VECTOR_SEARCH
  ATOMIC_MULTI_KEY = CAP_ATOMIC_MULTI_KEY
  EVENTUAL_SEARCH = CAP_EVENTUAL_SEARCH


class UnsupportedCapabilityError(RuntimeError):
  """The backend does not support the requested operation."""


class EmbeddingDimensionError(ValueError):
  """An embedding's width does not match the store's configured
  dimension.

  Raised by the backend on `upsert_symbol` before the vector row is
  written (the vec0 table has fixed column width). The pipeline
  classifies this as embed-deferred: the summary is intact, only the
  vector row is missing, so a repair pass with a matching model
  re-embeds without re-summarizing.

  Also raised at open time when the requested embedding dimension or
  model disagrees with the store's pinned config record; that failure
  is fatal (no run starts), not deferred.
  """


class IndexStore:
  """Abstract KV-shaped index store interface."""

  #: frozenset of capability names this backend supports.
  CAPABILITIES = frozenset()

  # Bookkeeping namespaces inside the "symbol" KV kind: side records
  # and per-package ledgers are stored alongside real symbol records
  # so that any KV backend can hold them without dedicated tables.
  # These are cross-backend *wire* constants — the exact key shapes
  # below are shared by every implementation and its sweeps — so they
  # live here rather than in any one backend. Do not encode key
  # prefixes or suffixes by hand elsewhere.
  SYMBOL_NS_INDEX = "index:"
  SYMBOL_NS_PACKAGE = "pkg:"

  @classmethod
  def side_record_key(cls, symbol_id):
    """KV key of the parse side record for one symbol."""
    return f"{cls.SYMBOL_NS_INDEX}{symbol_id}"

  @classmethod
  def dep_tree_key(cls, package_id):
    """KV key of the per-package dependency tree."""
    return f"{cls.SYMBOL_NS_PACKAGE}{package_id}:dep_tree_hash"

  @classmethod
  def imports_key(cls, package_id):
    """KV key of the per-package import-classification verdicts."""
    return f"{cls.SYMBOL_NS_PACKAGE}{package_id}:imports"

  @classmethod
  def websearch_findings_key(cls, package_id):
    """KV key of the per-package websearch findings ledger."""
    return f"{cls.SYMBOL_NS_PACKAGE}{package_id}:websearch_findings"

  @classmethod
  def deferred_key(cls, package_id):
    """KV key of the per-package deferred-symbols ledger."""
    return f"{cls.SYMBOL_NS_PACKAGE}{package_id}:deferred"

  def get(self, kind, key):
    """Return the JSON blob stored under (kind, key), or None if absent."""
    raise NotImplementedError

  def set(self, kind, key, blob):
    """Store the JSON-serializable `blob` under (kind, key), replacing
    any existing value."""
    raise NotImplementedError

  def delete(self, kind, key):
    """Remove the record stored under (kind, key), if any."""
    raise NotImplementedError

  def scan(self, kind):
    """Yield every JSON record (deserialized value) stored under `kind`.

    Ordering is backend-defined; callers must not rely on any
    particular key order.
    """
    raise NotImplementedError

  def kind_size(self, kind):
    """Return the number of records stored under `kind`."""
    raise NotImplementedError

  def get_file(self, package_id, relative_path):
    """Return stored source text for one file, or None when absent.

    Every backend must store source files: the index is the serving
    source of truth, so there is no capability opt-out.
    """
    raise NotImplementedError

  def put_file(self, package_id, relative_path, text):
    """Store source text for one file; identical content is idempotent."""
    raise NotImplementedError

  def delete_package_files(self, package_id, keep_paths=None):
    """Delete stored file references for a package.

    When ``keep_paths`` is None, every reference for the package is
    removed. Otherwise only references outside ``keep_paths`` are
    removed. Unreferenced content blobs are garbage-collected —
    immediately on some backends, deferred or best-effort on
    others (e.g. object stores); the file-reference removal itself
    is always observed immediately. Returns the number of file
    references removed.
    """
    raise NotImplementedError

  def set_completed(self, marker):
    """Record that the named pipeline stage/package is complete."""
    raise NotImplementedError

  def is_completed(self, marker):
    """Return True if `marker` was previously recorded complete."""
    raise NotImplementedError

  def get_pinned_config(self):
    """Return the store's pinned config record, or None if unpinned.

    The record is a single JSON dict pinning the facts about the
    index's contents that must agree across every indexing run that
    opens this store — currently the embedding model and dimension.
    Fields never supplied at open time stay None (unpinned) and adopt
    the first real value offered later; once a field holds a value,
    later opens supplying a different one are refused. Every backend
    must support the record: it is the only guard against silently
    mixing vectors from incompatible embedding models.
    """
    raise NotImplementedError

  def pin_config(self, config):
    """Replace the store's pinned config record with `config`."""
    raise NotImplementedError

  def search_text(self, query, language, limit=10):
    """Full-text search over one language's indexed symbol text.

    `language` is a required canonical key (`models.LANGUAGE_TAGS`).
    Raises `UnsupportedCapabilityError` if not supported.

    Returns up to `limit` hits, each a dict of the exact shape
    ``{"symbol_id": str, "score": float}``, sorted descending by
    score. Higher score always means a better match; absolute
    magnitudes are backend-specific and must never be compared
    across backends or queries — consumers should rely on rank
    order only (e.g. for reciprocal-rank fusion). Hit counts are
    best-effort: backends with approximate retrieval may return
    fewer than `limit` even when more matches exist.
    """
    raise NotImplementedError

  def search_vector(self, embedding, language, limit=10):
    """Vector (semantic) search over one language's symbol embeddings.

    `language` is a required canonical key (`models.LANGUAGE_TAGS`).
    Raises `UnsupportedCapabilityError` if not supported.

    Returns up to `limit` hits, each a dict of the exact shape
    ``{"symbol_id": str, "score": float}``, sorted descending by
    score. Higher score always means a better match (raw distance
    and similarity metrics alike must be monotonic-mapped onto
    that direction); absolute magnitudes are backend-specific and
    must never be compared across backends or queries — consumers
    should rely on rank order only (e.g. for reciprocal-rank
    fusion). Results may be approximate on backends using ANN
    indexes, and hit counts are best-effort: fewer than `limit`
    may be returned even when more neighbors exist.
    """
    raise NotImplementedError

  def transaction(self):
    """Return a context manager that atomically commits on success and
    rolls back on error; a no-op fallback if the backend lacks atomic
    multi-key support."""
    raise NotImplementedError

  def dependencies(self, symbol_id):
    """symbol_ids of the callee edges persisted for one symbol.

    Purely additive evidence attached by the indexer; a missing symbol
    or an empty edge set is an empty result, not an error.

    Edge targets are not guaranteed referentially intact: after a
    symbol or package deletion, backends without cheap reverse-edge
    removal may still report IDs whose `get_symbol` now returns
    None — callers must treat a missing dependency target as a
    dangling edge and skip it.
    """
    return []

  # These are the operations the indexer and query pipeline actually
  # use. A conforming backend MUST implement all of them; they may map
  # to several internal writes, but the effects of one call must be
  # observed atomically or not at all (a symbol must never appear
  # half-written to a concurrent reader).

  def upsert_symbol(self, symbol, dependencies=(), embedding=None, filestamps=()):
    """Persist one symbol record and everything attached to it.

    Args:
      symbol: `models.ExtractedSymbol` record to persist.
      dependencies: callee `symbol_id` strings to (re)attach as the
        symbol's complete outgoing edge set.
      embedding: optional vector to index for `search_vector`; a
        backend whose vector index dimension disagrees with the
        embedding raises `EmbeddingDimensionError` before any part
        of the symbol is searchable.
      filestamps: optional (path, mtime) pairs pinning the source
        files the symbol was extracted from.

    Implementations must keep the KV record and any search/vector
    indexes consistent: after this call returns, `get_symbol` sees
    the new record. Search-index visibility may lag on backends
    declaring `CAP_EVENTUAL_SEARCH` (external engines).
    """
    raise NotImplementedError

  def get_symbol(self, symbol_id):
    """Return the persisted symbol record for `symbol_id`, or None."""
    raise NotImplementedError

  def delete_symbol(self, symbol_id):
    """Remove a symbol and its attached search/vector/edge records.

    Reverse dependency edges pointing *at* the deleted symbol may
    linger on backends without cheap reverse-edge removal; callers
    must tolerate dangling IDs (see `dependencies`).
    """
    raise NotImplementedError

  def upsert_package(self, package):
    """Persist one `models.PackageRecord`, replacing any prior record
    with the same id."""
    raise NotImplementedError

  def get_package(self, package_id):
    """Return the persisted package record for `package_id`, or None."""
    raise NotImplementedError

  def delete_package(self, package_id):
    """Purge a package and everything hanging off it: its symbols
    (including search/vector rows and indexer side records), its
    stored source files, and every dependency edge touching the
    package's symbols."""
    raise NotImplementedError

  def close(self):
    """Release backend resources (connections, pools). Default no-op;
    connection-oriented backends override this."""
    return None

  def __enter__(self):
    return self

  def __exit__(self, exc_type, exc_value, traceback):
    self.close()
    return False


def _require_capability(store, name):
  """Raise `UnsupportedCapabilityError` if `store` lacks `name`."""
  if name not in store.CAPABILITIES:
    raise UnsupportedCapabilityError(
        f"The backend {type(store).__name__} does not support {name}")


def parse_index_store_uri(uri):
  """Split an `index_store_uri` into `(scheme, rest)`.

  `rest` is the raw remainder of the URI after the first `:`, left
  untouched: network-backed schemes keep their authority component
  (`mongodb://host:27017/db` -> `//host:27017/db`). Interpretation
  of `rest` is entirely up to the backend — the sqlite backend
  strips leading `//` so its local file forms (`sqlite:<path>`,
  `sqlite://<path>`, `sqlite:///<path>`) all yield the same path.
  Raises `UnsupportedCapabilityError` when `uri` has no `<scheme>:`
  prefix. The scheme is not validated and `~` is not expanded here —
  dispatch (`open_index_store`) and the consumers own those, as
  before.
  """
  scheme, sep, rest = uri.partition(":")
  if not sep:
    raise UnsupportedCapabilityError(
        f"The index_store_uri {uri!r} lacks a scheme (expected `sqlite:...`)")
  return scheme, rest


StorageRegistration = namedtuple("StorageRegistration", ("name", "store"))

# Index-store backends are discovered by enumeration, not by a
# hardcoded module list: every `*_store.py` module next to this file
# is imported, and any module declaring a `STORAGE_INTERFACES` global
# (a tuple of `StorageRegistration`) contributes its schemes to the
# registry. A module without the global registers nothing — the naming
# convention is only the discovery hint, the global is the contract.
#
# Discovery imports every `*_store.py` module, so backend modules must
# import cleanly without their optional wheels; a backend imports its
# wheel inside its class/factory, so a missing wheel fails hard at
# `open_index_store` (when the constructor runs), with the natural
# ImportError naming the wheel — no synthetic diagnostics here.


class _InterfaceRegistry:
  """Scheme -> `StorageRegistration` map, built once by enumeration.

  Held in a caller-owned object instead of module globals (the
  codebase-wide rule: no run-time-writable module state). The cache
  lives on the instance; `rescan()` rebuilds it (tests use that to
  re-scan after dropping a stub module).
  """

  def __init__(self):
    self._by_scheme = {}
    self._order = ()

  def _scan(self):
    registry = {}
    order = []
    package_dir = os.path.dirname(os.path.abspath(__file__))
    prefix = __name__.rsplit(".", 1)[0]
    for entry in sorted(os.listdir(package_dir)):
      if not entry.endswith("_store.py") or entry.startswith("_"):
        continue
      module = importlib.import_module(f"{prefix}.{entry[:-3]}")
      for registration in getattr(module, "STORAGE_INTERFACES", ()):
        existing = registry.get(registration.name)
        if existing is not None:
          raise RuntimeError(
              f"Index store scheme {registration.name!r} registered by both "
              f"{existing.store.__module__} and "
              f"{registration.store.__module__}")
        registry[registration.name] = registration
        order.append(registration.name)
    return registry, tuple(order)

  def get(self, scheme):
    if not self._by_scheme:
      self.rescan()
    return self._by_scheme.get(scheme)

  def schemes(self):
    if not self._by_scheme:
      self.rescan()
    return self._order

  def rescan(self):
    self._by_scheme, self._order = self._scan()
    return self._by_scheme


_REGISTRY = _InterfaceRegistry()


def open_index_store(uri, **kwargs):
  """Open a store from `index_store_uri`.

  Schemes (discovered from the `STORAGE_INTERFACES` globals of the
  `*_store.py` modules next to this file):

  - `sqlite:<path>` — the v1 embedded backend (`~` expands to the home
    directory).
  - `postgres://user:pass@host:port/db` — a PostgreSQL backend on an
    external server (apt/Docker/managed).
  - `postgres-embed:<data-dir>` — the same PostgreSQL backend on an
    embedded pgserver instance booted in `<data-dir>` (Unix socket).
    Requires the `pgserver` wheel (CPython 3.9-3.12 only) and `psycopg`.
  - `lance:<data-dir>` — an embedded LanceDB backend in `<data-dir>`.
  - `lance://<host>/<path>` — the same backend on a remote object
    store (S3/GCS/Azure). Requires the optional `lancedb` wheel
    (`pip install ai-librarian[lance]`).

  Unknown schemes raise `UnsupportedCapabilityError` with a loud
  diagnostic naming the discovered schemes. A known scheme whose
  optional wheel is missing raises the backend's own ImportError when
  its constructor runs — discovery never swallows import errors.
  """
  scheme, _ = parse_index_store_uri(uri)
  registration = _REGISTRY.get(scheme)
  if registration is None:
    raise UnsupportedCapabilityError(
        f"Unknown index_store_uri scheme {scheme!r} (supported: "
        f"{', '.join(repr(s) for s in _REGISTRY.schemes())})")
  return registration.store(uri=uri, **kwargs)


@contextlib.contextmanager
def _noop_transaction(store):
  """Fallback for backends without atomic multi-key support."""
  yield


class _SearchMethodsMixin:
  """Capability-guarded public wrappers for optional store features."""

  def search_text(self, query, language, limit=10):
    _require_capability(self, CAP_TEXT_SEARCH)
    return self._search_text(query, language, limit)

  def search_vector(self, embedding, language, limit=10):
    _require_capability(self, CAP_VECTOR_SEARCH)
    return self._search_vector(embedding, language, limit)

  def transaction(self):
    if CAP_ATOMIC_MULTI_KEY in self.CAPABILITIES:
      return self._transaction()
    return _noop_transaction(self)


for _name, _method in list(vars(_SearchMethodsMixin).items()):
  if _name.startswith("__") or not callable(_method):
    continue
  setattr(IndexStore, _name, _method)
