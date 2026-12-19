"""Graceful shutdown for long-running indexing runs.

Installs SIGINT/SIGTERM handlers that request a stop at the next
package boundary instead of killing the process mid-stage. The
current package finishes (so its completion marker is written and a
restart skips it), then the run drains cleanly: remaining queue
entries are left unstarted, the parse pool and store close through
the existing `finally` paths.

A second signal restores the default disposition and re-raises, so an
operator can always force-kill a wedged run.

The guard is a module-level singleton because `main` installs it once
and both the `index` and `auto-index` loops poll the same event.
"""

import logging
import signal
import threading

_LOG = logging.getLogger("ai_librarian.shutdown")

#: Shell convention for "terminated by SIGINT": 128 + signal.SIGINT.
#: Returned on a graceful stop so callers (scripts, CI) can
#: distinguish "finished" (0) from "interrupted" (130).
EXIT_INTERRUPTED = 128 + signal.SIGINT


class ShutdownGuard:
  """Cooperative stop flag wired to SIGINT/SIGTERM.

  `install` swaps the handlers (main thread only; silently no-ops
  elsewhere, e.g. under test runners or non-main threads). The first
  signal sets the stop event; the second restores the previous
  handler and re-raises, preserving the pre-existing Ctrl-C
  semantics for force-kill.
  """

  def __init__(self):
    self._stop = threading.Event()
    self._previous = {}

  @property
  def stop_requested(self):
    """True once a shutdown signal has been received."""
    return self._stop.is_set()

  def request_stop(self, signum=None):
    """Record a stop request. Returns False when already stopping."""
    if self._stop.is_set():
      return False
    self._stop.set()
    _LOG.warning(
        "Shutdown requested (signal %s); finishing the current package,"
        " then stopping. Send the signal again to force-quit.", signum)
    return True

  def install(self):
    """Replace SIGINT/SIGTERM with the cooperative handler."""
    for sig in (signal.SIGINT, signal.SIGTERM):
      try:
        self._previous[sig] = signal.signal(sig, self._handle)
      except (ValueError, OSError):
        # Not the main thread (ValueError) or unsupported platform.
        pass

  def restore(self):
    """Put the original handlers back."""
    for sig, handler in self._previous.items():
      try:
        signal.signal(sig, handler)
      except (ValueError, OSError):
        pass
    self._previous.clear()

  def _handle(self, signum, frame):
    del frame  # unused; the flag is the whole response
    if self.request_stop(signum):
      return
    # Second signal: restore the previous disposition and re-raise so
    # the default action (KeyboardInterrupt / terminate) applies.
    previous = self._previous.get(signum, signal.SIG_DFL)
    signal.signal(signum, previous)
    signal.raise_signal(signum)


#: Run-level singleton, installed by `cli.main` for the whole run.
GUARD = ShutdownGuard()
