"""Shared fixtures: sys.path bootstrap, FakeLLM re-export, store factory.

The `FakeLLM` double lives here per plan §5.2: scripted queues
(`queue` / `queue_error`), an invocation log filled before every call,
and a deterministic sha256-based `embed()`.
"""

import os
import sys

_SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
if _SRC not in sys.path:
  sys.path.insert(0, _SRC)

import pytest

from ai_librarian.llm.transport import FakeLLM  # noqa: F401 (re-export)
from ai_librarian.storage.sqlite_store import SQLiteIndexStore

__all__ = ["FakeLLM"]


@pytest.fixture
def index_store(tmp_path):
  store = SQLiteIndexStore(uri=str(tmp_path / "index.db"))
  yield store
  store.close()


@pytest.fixture
def fake_transport():
  return FakeLLM()
