"""Shared fixtures: sys.path bootstrap, FakeLLM re-export, store factory.

The `FakeLLM` double lives here: scripted queues
(`queue` / `queue_error`), an invocation log filled before every call,
and a deterministic sha256-based `embed()`.
"""

import os
import sys
import tempfile

_SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
if _SRC not in sys.path:
  sys.path.insert(0, _SRC)

import pytest

from ai_librarian.llm.transport import FakeLLM  # noqa: F401 (re-export)
from ai_librarian.storage.sqlite_store import SQLiteIndexStore

__all__ = ["FakeLLM", "rootless_adapter", "parse_one"]


def parse_one(adapter_cls, rel, content, package_root=None, adapter=None, extra=None):
  """Parse a single file through the adapter's public batch `parse`.

  Test-side replacement for the old per-file `extract_file` entry
  point: the batch contract is the only public surface, so tests
  drive it the same way the parse stage does. An in-context adapter
  is built when the adapter needs worker wiring (C++/SV); the local
  ``run_parse`` dispatches the request through ``worker.serve``
  in-process (no spawned child), keeping the tests hermetic.
  Pass ``adapter=`` to reuse a prepared instance (root-bound naming
  probes, e.g. ``rootless_adapter``) instead of a fresh construction.
  """
  from ai_librarian.parsing.base import ParseContext
  from ai_librarian.parsing.worker import serve

  def run_parse(request):
    return serve(request)

  if adapter is not None:
    if adapter_cls.WORKER_KIND is None:
      adapter.parse_ctx = ParseContext(texts={rel: content})
    else:
      adapter.parse_ctx = ParseContext(run_parse=run_parse)
    return adapter.parse([rel])[rel]
  if adapter_cls.WORKER_KIND is None:
    adapter = adapter_cls(package_root or os.getcwd(),
                          parse_ctx=ParseContext(texts={rel: content}))
    return adapter.parse([rel])[rel]
  # Worker-backed adapters parse via wrapper TUs/includes built from
  # disk, so the file must exist under a real package root: one temp
  # package per call, file written at ``rel``, parse, cleanup.
  import shutil
  import tempfile
  root = package_root or tempfile.mkdtemp(prefix="parse-one-")
  created = not package_root
  try:
    target = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(target) or root, exist_ok=True)
    with open(target, "w", encoding="utf-8") as handle:
      handle.write(content)
    # Sibling files the parse's include resolution needs (header/impl
    # pairs): written next to the target so the wrapper TU resolves.
    for extra_rel, extra_text in (extra or {}).items():
      extra_path = os.path.join(root, *extra_rel.split("/"))
      os.makedirs(os.path.dirname(extra_path) or root, exist_ok=True)
      with open(extra_path, "w", encoding="utf-8") as handle:
        handle.write(extra_text)
    adapter = adapter_cls(root, parse_ctx=ParseContext(run_parse=run_parse))
    return adapter.parse([rel])[rel]
  finally:
    if created:
      shutil.rmtree(root, ignore_errors=True)


def rootless_adapter(adapter_cls):
  """A path-bound adapter over an empty package root (detects no roots).

  Adapters require a real ``package_root`` directory; extraction-only
  tests that pin naming against a *path* (``pkg/mod.py``) bind this
  shared empty tree instead of a fixture tree. One directory per
  process is enough: detection over an empty tree finds nothing, so
  the instance behaves exactly like the old rootless convention.
  """
  if not hasattr(rootless_adapter, "_root"):
    rootless_adapter._root = tempfile.mkdtemp(prefix="ai-librarian-rootless-")
  return adapter_cls(rootless_adapter._root)


@pytest.fixture
def index_store(tmp_path):
  store = SQLiteIndexStore(uri=str(tmp_path / "index.db"))
  yield store
  store.close()


@pytest.fixture
def fake_transport():
  return FakeLLM()


@pytest.fixture
def clang():
  """Live clang session for C++ pipeline tests; skipped when absent.

  The C++ pipeline hard-requires libclang-ng — a package without it
  fails loudly in production, so the fixture is the test-side
  equivalent: no session, no C++ pipeline test. Library availability
  is probed through the toolchain prefix (the same check production
  raises on).
  """
  from ai_librarian.parsing.cpp.clang_ng_backend import ClangUnavailable
  from ai_librarian.parsing.cpp.clang_session import ClangSession

  session = ClangSession()
  try:
    session.toolchain_prefix()
  except ClangUnavailable as exc:
    pytest.skip(f"libclang unavailable: {exc}")
  return session
