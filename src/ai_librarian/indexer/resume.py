"""Cross-run resume: skip packages that already finished indexing.

A package counts as done only when its completion marker
(``package:<id>:<version>``, written *last* by BookkeepingStage) is
present for the version recorded in the stored package record. A run
interrupted mid-package has no marker, so it is re-done from scratch
— which is safe because per-record autocommit + the bookkeeping write
order leave partial state consistent and retryable.

Reads go through the public IndexStore API only, so the check works
identically on the SQLite, Postgres and embedded backends.
"""

import logging

_LOG = logging.getLogger("ai_librarian.resume")


def _record_version(record):
  """Version field of a stored package record (dict or dataclass)."""
  if isinstance(record, dict):
    return record.get("version")
  return getattr(record, "version", None)


def completed_version(store, package_id):
  """Version whose completion marker exists for `package_id`, else None.

  None means "not fully indexed": no record at all (never indexed),
  or a record whose marker is missing (interrupted or partially
  repaired).
  """
  if not package_id:
    return None
  record = store.get("package", package_id)
  if not record:
    return None
  version = _record_version(record)
  if not version:
    return None
  if store.is_completed(f"package:{package_id}:{version}"):
    return version
  return None
