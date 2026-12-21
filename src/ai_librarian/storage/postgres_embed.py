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

__all__ = ["open_embedded"]

from ai_librarian.storage.base import register_index_store  # noqa: E402


@register_index_store("postgres-embed")
def open_embedded(uri, **kwargs):
  """Open a `PostgresIndexStore` on an embedded pgserver instance.

  `uri` is `postgres-embed:<data-dir>`; the data directory is created
  on first use and reused afterwards. `~` expands to the home
  directory, matching the sqlite backend's path handling. Additional
  `kwargs` (embedding_dimension, embedding_model, ...) are forwarded
  to the store untouched.
  """
  try:
    import pgserver
  except ImportError as error:
    raise UnsupportedCapabilityError(
        "The 'postgres-embed' scheme requires the pgserver wheel "
        "(pip install 'ai-librarian[postgres-embed]'); note it publishes "
        "no wheels for CPython 3.13+ — use an external server with the "
        "'postgres' scheme instead") from error

  from ai_librarian.storage.base import parse_index_store_uri
  from ai_librarian.storage.postgres_store import PostgresIndexStore

  _, datadir = parse_index_store_uri(uri)
  if not datadir:
    raise UnsupportedCapabilityError(
        f"The postgres-embed scheme requires a data directory: "
        f"`postgres-embed:<path>` (got {uri!r})")
  server = pgserver.get_server(pathlib.Path(datadir).expanduser())
  return PostgresIndexStore(uri=server.get_uri(), **kwargs)


# Imported after the try block above so the error message names the
# wheel, not an ImportError traceback.
from ai_librarian.storage.base import UnsupportedCapabilityError  # noqa: E402
