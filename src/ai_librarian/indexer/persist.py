"""Persist helpers for the summarize stage: symbol upserts and embeddings.

Extracted from summarize.py (step 9 of the refactor plan): the three
helpers `_upsert_member` invokes synchronously (persist_structural,
upsert_embedded, embedding_text) and the `EmbeddingFailedError`
contract it raises on embed failure. Failure semantics live here so
the summarize stage reads one seam.

Public surface:
  persist_structural_member(store, dependencies, metadata)
                          — structural row before any embedding call
  upsert_embedded(store, member, metadata, dependencies, embedding)
                          — upsert with embedding; classifies width mismatch
  embedding_text(metadata, symbol) — the embed input text
  EmbeddingFailedError    — embed-failure contract (defer reason "embed")
"""

import logging

from ai_librarian.storage.base import EmbeddingDimensionError

_LOG = logging.getLogger(__name__)

__all__ = [
    "EmbeddingFailedError",
    "embedding_text",
    "persist_structural_member",
    "upsert_embedded",
]


class EmbeddingFailedError(Exception):
  """Embedding failed after the structural row was persisted.

  Raised by ``_upsert_member`` so the item lands in the deferred
  ledger while the symbol stays text-searchable (summary, no vector).
  """


def embedding_text(metadata, symbol):
  keywords = " ".join(symbol.keywords or ())
  return " ".join(part for part in (metadata.qualified_name, metadata.signature,
                                    metadata.summary, keywords) if part)


def persist_structural_member(store, dependencies, metadata):
  """Persist the structural record before any embedding call.

  Every deferral path (chat failure, cascade skip, embed failure)
  leaves the symbol text-searchable — the regression guard for the
  real-repo run where a mid-summarize 401 erased the whole package.
  """
  store.upsert_symbol(
      metadata,
      dependencies=sorted(dependencies),
      embedding=None,
  )


def upsert_embedded(store, member, metadata, dependencies, embedding):
  """Upsert with the embedding, classifying width mismatches.

  N-09: a store built for a different embedding dimension rejects the
  vector row with a typed error; the same rows are rewritten without
  the vector (the aborted call's autocommit scope rolled its KV/FTS
  rows back, the explicit-transaction path is idempotent) and the
  caller's `EmbeddingFailedError` handler marks the item embed-deferred —
  summary intact, no crash of the summarize stage.
  """
  try:
    store.upsert_symbol(
        metadata,
        dependencies=dependencies,
        embedding=embedding,
    )
  except EmbeddingDimensionError as error:
    store.upsert_symbol(
        metadata,
        dependencies=dependencies,
        embedding=None,
    )
    raise EmbeddingFailedError(str(error)) from error
