"""Observability setup, self-contained copy.

The compact header mirrors `ai_librarian`'s `logging_setup.py`
(`py_misc_utils.alog` style) but is a standalone copy — this tool must
not depend on ai_librarian code. Vendoring note: kept in sync manually
with `src/ai_librarian/logging_setup.py`; diff the two when changing
either. Log lines look like:

    LEVELYYMMDD HH:MM:SS.ffffff;PID;MODULE[;EXTRA...]
    IN20261128 10:12:33.481002;4711;app: superproxy serving 5 handlers

Multi-line messages repeat the header on every line. Not carried over
from ai_librarian: FailureTally (the proxy has no failure ledger) and
per-module level overrides (a five-file tool has no use for them).
"""

import logging
import math
import os
import sys
import time

__all__ = [
    "SPAM",
    "VERBOSE",
    "DEBUG0",
    "DEBUG1",
    "DEBUG2",
    "DEBUG3",
    "EXTENDED_LEVELS",
    "Formatter",
    "setup_logging",
]

SPAM = 8
VERBOSE = 9
DEBUG0 = 11
DEBUG1 = 12
DEBUG2 = 13
DEBUG3 = 14

EXTENDED_LEVELS = {
    "SPAM": SPAM,
    "VERBOSE": VERBOSE,
    "DEBUG0": DEBUG0,
    "DEBUG1": DEBUG1,
    "DEBUG2": DEBUG2,
    "DEBUG3": DEBUG3,
}

# Level names accepted by SUPERPROXY_LOG_LEVEL, ordered.
_LEVEL_ALIASES = {
    "spam": SPAM,
    "verbose": VERBOSE,
    "debug0": DEBUG0,
    "debug1": DEBUG1,
    "debug2": DEBUG2,
    "debug3": DEBUG3,
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}

# Two-character header ids, `py_misc_utils.alog` compatible.
_SHORT_LEVEL_IDS = {
    logging.CRITICAL: "CR",
    logging.ERROR: "ER",
    logging.WARNING: "WA",
    logging.INFO: "IN",
    logging.DEBUG: "DE",
    SPAM: "SP",
    VERBOSE: "VB",
    DEBUG0: "D0",
    DEBUG1: "D1",
    DEBUG2: "D2",
    DEBUG3: "D3",
}

_LEVELS_REGISTERED = False


def _add_levels():
  """Register the extended levels on the logging module (run once).

  Mirrors `py_misc_utils.alog`: only `logging.addLevelName` is called —
  that is what makes `record.levelname` and `getLevelName()` spell the
  names correctly, and nothing else is needed. Convenience methods on
  `logging.Logger` are deliberately NOT injected; call
  `logger.log(DEBUG1, ...)` instead. Registration happens inside
  `setup_logging()` rather than at import so that merely importing this
  module has no global side effect.
  """
  global _LEVELS_REGISTERED
  if _LEVELS_REGISTERED:
    return
  for name, level in EXTENDED_LEVELS.items():
    logging.addLevelName(level, name)
  _LEVELS_REGISTERED = True


def _resolve_level(name):
  key = str(name).strip().lower()
  if key in _LEVEL_ALIASES:
    return _LEVEL_ALIASES[key]
  try:
    return int(name)
  except (TypeError, ValueError):
    raise ValueError(f"Unknown log level {name!r}") from None


class Formatter(logging.Formatter):
  """`py_misc_utils.alog`-compatible formatter with compact headers.

  Header format: `LEVELYYMMDD HH:MM:SS.ffffff;PID;MODULE[;EXTRA...]`
  (e.g. `IN20261128 10:12:33.481002;4711;app`), one header per
  message line for multi-line messages.
  """

  def __init__(self, emit_extra=None):
    super().__init__()
    self.emit_extra = list(emit_extra or ())

  def format(self, record):
    header = self.make_header(record)
    message = (record.msg % record.args) if record.args else record.msg
    return "\n".join(f"{header}: {ln}" for ln in message.split("\n"))

  def formatTime(self, record, datefmt=None):
    if datefmt:
      return time.strftime(datefmt, time.localtime(record.created))
    tstr = time.strftime("%Y%m%d %H:%M:%S", time.localtime(record.created))
    usecs = math.modf(record.created)[0] * 1e6
    return f"{tstr}.{usecs:06.0f}"

  def make_header(self, record):
    lid = _SHORT_LEVEL_IDS.get(record.levelno, record.levelname[:2])
    header = f"{lid}{self.formatTime(record)};{os.getpid()};{record.module}"
    if self.emit_extra:
      extras = [str(getattr(record, name, None)) for name in self.emit_extra]
      header = f"{header};{';'.join(extras)}"
    return header


def setup_logging(log_level="info", log_file=None, emit_extra=None):
  """Install root handlers; returns the resolved root level (int).

  Defaults to **stderr**. Call this *before* building the Flask app:
  a root handler present at `app.logger` first use makes Flask skip
  its own default handler, so every record flows through the compact
  formatter above.
  """
  _add_levels()
  level = _resolve_level(log_level)
  root = logging.getLogger()
  root.setLevel(level)
  for handler in list(root.handlers):
    root.removeHandler(handler)
  formatter = Formatter(emit_extra=emit_extra)
  stream = logging.StreamHandler(sys.stderr)
  stream.setFormatter(formatter)
  root.addHandler(stream)
  if log_file:
    file_handler = logging.FileHandler(log_file)
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)
  return level
