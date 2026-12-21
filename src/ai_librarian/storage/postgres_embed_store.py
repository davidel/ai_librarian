"""Embedded-Postgres provisioning shim for the postgres backend.

`postgres-embed:<data-dir>` boots (or reuses) a pgserver-managed
PostgreSQL instance rooted at `<data-dir>` and hands `PostgresIndexStore`
a Unix-socket connection URI. The store itself is scheme-agnostic —
this module only owns the "how does the server come into existence"
question, so all storage behavior lives in `postgres_store.py` and is
exercised by the same contract suite.

The pgserver singleton registry keys servers by data-dir path, so two
`postgres-embed` URIs pointing at the same directory share one
postmaster (the postmaster lock enforces this regardless).
"""

import pathlib

__all__ = ["open_embedded", "STORAGE_INTERFACES"]

from ai_librarian.storage.base import (  # noqa: E402
    StorageRegistration, UnsupportedCapabilityError,
)


def open_embedded(uri, **kwargs):
  """Open a `PostgresIndexStore` on an embedded pgserver instance.

  `uri` is `postgres-embed:<data-dir>`; the data directory is created
  on first use and reused afterwards. `~` expands to the home
  directory, matching the sqlite backend's path handling. Additional
  `kwargs` (embedding_dimension, embedding_model, ...) are forwarded
  to the store untouched.
  """
  import pgserver

  from ai_librarian.storage.base import parse_index_store_uri
  from ai_librarian.storage.postgres_store import PostgresIndexStore

  _, datadir = parse_index_store_uri(uri)
  if not datadir:
    raise UnsupportedCapabilityError(
        f"The postgres-embed scheme requires a data directory: "
        f"`postgres-embed:<path>` (got {uri!r})")
  server = pgserver.get_server(pathlib.Path(datadir).expanduser())
  return PostgresIndexStore(uri=server.get_uri(), **kwargs)


#: Scheme registration for the directory-enumeration registry in
#: `base.py` (see `StorageRegistration`). A missing pgserver wheel
#: surfaces as a natural ImportError when the factory runs.
STORAGE_INTERFACES = (StorageRegistration("postgres-embed", open_embedded),)
