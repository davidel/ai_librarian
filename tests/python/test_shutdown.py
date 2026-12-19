"""Tests for the graceful-shutdown guard (public API only).

Signals are delivered via `signal.raise_signal` to the real handler,
so the tests exercise the actual SIGINT/SIGTERM code paths.
"""

import signal

from ai_librarian.shutdown import ShutdownGuard


def test_first_signal_sets_stop_flag():
  guard = ShutdownGuard()
  guard.install()
  try:
    signal.raise_signal(signal.SIGTERM)
    assert guard.stop_requested
  finally:
    guard.restore()


def test_sigint_also_requests_stop():
  guard = ShutdownGuard()
  guard.install()
  try:
    signal.raise_signal(signal.SIGINT)
    assert guard.stop_requested
  finally:
    guard.restore()


def test_second_signal_restores_previous_handler():
  guard = ShutdownGuard()
  guard.install()
  try:
    signal.raise_signal(signal.SIGTERM)
    assert guard.stop_requested
    # Second signal must NOT be swallowed: with the previous handler
    # restored, raising SIGINT surfaces as KeyboardInterrupt.
    import pytest
    with pytest.raises(KeyboardInterrupt):
      signal.raise_signal(signal.SIGINT)
  finally:
    guard.restore()


def test_restore_puts_default_handler_back():
  guard = ShutdownGuard()
  guard.install()
  guard.restore()
  assert signal.getsignal(signal.SIGTERM) is not guard._handle


def test_request_stop_is_idempotent():
  guard = ShutdownGuard()
  assert guard.request_stop(signal.SIGTERM)
  assert not guard.request_stop(signal.SIGTERM)
  assert guard.stop_requested
