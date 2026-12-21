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

__all__ = [
    "CAP_ATOMIC_MULTI_KEY",
    "CAP_EVENTUAL_SEARCH",
    "CAP_TEXT_SEARCH",
    "CAP_VECTOR_SEARCH",
    "Capability",
    "EmbeddingDimensionError",
    "IndexStore",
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


#: Scheme-keyed registry of index-store factories. Values are lazy:
#: `(module_path, attribute_name)` pairs resolved on first use, so a
#: backend's optional wheels (pgserver, lancedb, ...) are only imported
#: when its scheme is actually opened — the same lazy-factory shape the
#: language-adapter registry would need if adapters were optional.
_STORE_SCHEMES = {}
#: Registration order, kept for the unknown-scheme diagnostic.
_STORE_SCHEME_ORDER = []

#: Backend modules that self-register via `@register_index_store`.
#: Importing this package must NOT import every backend eagerly — the
#: wheels behind them are optional — so registration happens on the
#: first `open_index_store` call instead.
_BACKEND_MODULES = (
    "ai_librarian.storage.sqlite_store",
    "ai_librarian.storage.postgres_store",
    "ai_librarian.storage.postgres_embed",
    "ai_librarian.storage.lance_store",
)


def register_index_store(scheme):
  """Decorator binding a backend class (or factory callable) to a URI
  scheme. Backend modules self-register at import, mirroring
  `parsing.language_registry.register_adapter`."""

  def _bind(factory):
    entry = (factory.__module__, factory.__name__)
    existing = _STORE_SCHEMES.get(scheme)
    if existing is not None:
      # Idempotent re-registration: a module re-executed after a test
      # evicted it from sys.modules rebinds the same class. Compare the
      # class NAME only — the module path can differ between import
      # roots (`src.ai_librarian...` vs `ai_librarian...`) for one and
      # the same class.
      if existing[1] == entry[1]:
        _STORE_SCHEMES[scheme] = entry
        return factory
      raise RuntimeError(f"index store scheme {scheme!r} already registered "
                         f"({existing}, new binding {entry})")
    _STORE_SCHEMES[scheme] = entry
    _STORE_SCHEME_ORDER.append(scheme)
    return factory

  return _bind


def _registered_factory(scheme):
  """Resolve one lazy registry entry, importing its module on demand."""
  _ensure_schemes_registered()
  entry = _STORE_SCHEMES.get(scheme)
  if entry is None:
    raise UnsupportedCapabilityError(
        f"Unknown index_store_uri scheme {scheme!r} (supported: "
        f"{', '.join(repr(s) for s in _STORE_SCHEME_ORDER)})")
  module_path, attribute = entry
  # Normalize dual import roots: part of the test suite reaches the
  # package through a `src.`-prefixed sys.path entry, so a backend can
  # register under `src.ai_librarian...` while consumers import the
  # canonical `ai_librarian...` — two module objects for one file. The
  # canonical alias is the one every consumer (and isinstance check)
  # uses, so resolve through it.
  canonical = module_path[len("src."):] if module_path.startswith("src.") \
      else module_path
  import importlib
  module = importlib.import_module(canonical)
  return getattr(module, attribute)


def _ensure_schemes_registered():
  """Import every backend module once. Idempotent: Python caches
  modules, and `register_index_store` is a no-op-safe double-bind
  guard (raising on a genuine conflict, tolerating a re-import)."""
  import importlib
  for module_path in _BACKEND_MODULES:
    try:
      importlib.import_module(module_path)
    except ImportError:
      # A backend whose optional wheel is absent cannot even import
      # its module (either a bare ModuleNotFoundError or the backend's
      # own loud ImportError); that is fine — its scheme simply never
      # registers, and opening it produces the loud missing-wheel
      # diagnostic in `open_index_store` rather than a traceback.
      continue
  # A module that failed to import (missing wheel) never registered,
  # so schemes it owns are absent from the registry. Distinguish that
  # case from a genuinely unknown scheme so the error is actionable.
  return None


def open_index_store(uri, **kwargs):
  """Open a store from `index_store_uri`.

  Schemes (registered by the backend modules themselves — see
  `register_index_store`):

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
  diagnostic naming the scheme; known schemes whose optional wheel is
  missing raise one naming the pip extra.
  """
  scheme, _ = parse_index_store_uri(uri)
  _ensure_schemes_registered()
  entry = _STORE_SCHEMES.get(scheme)
  if entry is None:
    # Distinguish "never heard of it" from "its wheel is missing":
    # a known-but-unregistered scheme means the backend module failed
    # to import, i.e. the optional dependency is absent.
    missing = _WHEEL_FOR_SCHEME.get(scheme)
    if missing:
      raise UnsupportedCapabilityError(
          f"The {scheme!r} scheme requires the optional {missing} wheel; "
          f"install it with `pip install ai-librarian[{missing}]`")
    raise UnsupportedCapabilityError(
        f"Unknown index_store_uri scheme {scheme!r} (supported: "
        f"{', '.join(repr(s) for s in _STORE_SCHEME_ORDER)})")
  factory = _registered_factory(scheme)
  return factory(uri=uri, **kwargs)


#: Scheme -> pip extra name, for the loud missing-wheel diagnostic.
#: `sqlite` and `postgres` have no optional wheel (stdlib / always-imported
#: module), so they are absent: an unregistered non-optional scheme is a
#: genuine registry bug and keeps the "unknown scheme" error.
_WHEEL_FOR_SCHEME = {
    "postgres-embed": "postgres-embed",
    "lance": "lance",
}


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
