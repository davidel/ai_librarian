"""IndexStore: the single seam between persistence and consumers.

The interface is KV-shaped: consumers pass opaque keys and JSON blobs;
no lookup mechanisms or schema details are exposed (no BM25/ANN
vocabulary) — the future backend is expected to be a non-SQL KV/object
store. Backends are selected by the `index_store_uri` scheme
(`sqlite://` in v1); unsupported operations raise
`UnsupportedCapabilityError`.
"""

import contextlib

__all__ = [
    "CAP_ATOMIC_MULTI_KEY",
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
    """Yield every key stored under `kind`."""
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
    removed. Unreferenced content blobs are garbage-collected.
    Returns the number of file references removed.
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
    """Full-text search over one language's indexed symbol text; returns
    up to `limit` hits. `language` is a required canonical key
    (`models.LANGUAGE_TAGS`). Raises `UnsupportedCapabilityError` if not
    supported."""
    raise NotImplementedError

  def search_vector(self, embedding, language, limit=10):
    """Vector (semantic) search over one language's symbol embeddings;
    returns up to `limit` hits. `language` is a required canonical key
    (`models.LANGUAGE_TAGS`). Raises `UnsupportedCapabilityError` if not
    supported."""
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
    """
    return []


def _require_capability(store, name):
  """Raise `UnsupportedCapabilityError` if `store` lacks `name`."""
  if name not in store.CAPABILITIES:
    raise UnsupportedCapabilityError(
        f"The backend {type(store).__name__} does not support {name}")


def parse_index_store_uri(uri):
  """Split an `index_store_uri` into `(scheme, path)`.

  One leading `//` is stripped from the path, so `sqlite:<path>`,
  `sqlite://<path>` and `sqlite:///<path>` all yield the same path.
  Raises `UnsupportedCapabilityError` when `uri` has no `<scheme>:`
  prefix. The scheme is not validated and `~` is not expanded here —
  dispatch (`open_index_store`) and the consumers own those, as
  before.
  """
  scheme, sep, path = uri.partition(":")
  if not sep:
    raise UnsupportedCapabilityError(
        f"The index_store_uri {uri!r} lacks a scheme (expected `sqlite:...`)")
  if path.startswith("//"):
    path = path[2:]
  return scheme, path


def open_index_store(uri, **kwargs):
  """Open a store from `index_store_uri`.

  `sqlite:<path>` opens the v1 embedded backend (`~` expands to the
  home directory). Unknown schemes raise `UnsupportedCapabilityError`
  with a loud diagnostic naming the scheme.
  """
  scheme, _ = parse_index_store_uri(uri)
  if scheme == "sqlite":
    from ai_librarian.storage.sqlite_store import SQLiteIndexStore
    return SQLiteIndexStore(uri=uri, **kwargs)
  raise UnsupportedCapabilityError(
      f"Unknown index_store_uri scheme {scheme!r} (supported: 'sqlite')")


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
