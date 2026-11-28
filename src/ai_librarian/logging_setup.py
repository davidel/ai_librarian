"""Observability setup.

One module consumed by CLI and MCP entrypoints: installs the
`alog`-style compact formatter and the extended levels (SPAM=8,
VERBOSE=9, DEBUG0..DEBUG3=11..14), honors
`--log_level/--log_file/--log_mod_levels/--log_emit_extra`, and defaults
to **stderr** — which enforces the MCP stdio rule (stdout is reserved
for tool payloads) by construction.

Log lines use the `py_misc_utils.alog` compact header:

    LEVELYYMMDD HH:MM:SS.ffffff;PID;MODULE[;EXTRA...]

for example:

    IN20261128 10:12:33.481002;4711;gateway: indexed 42 symbols

Multi-line messages repeat the header on every line.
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
    "FailureTally",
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

# Level names accepted by --log_level / --log_mod_levels, ordered.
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


def _register_levels():
  """Idempotently register the extended levels on the logging module."""
  for name, level in EXTENDED_LEVELS.items():
    lower = name.lower()
    if not hasattr(logging, name):
      logging.addLevelName(level, name)
      setattr(logging, name, level)
      if not hasattr(logging, lower):

        def _make_logger_method(level_value, method_name):

          def method(self, message, *args, **kwargs):
            if self.isEnabledFor(level_value):
              # stacklevel=2 attributes the record to the *caller's*
              # module, so the header's MODULE field matches alog's
              # (std logging's own convenience methods rely on the
              # same mechanism).
              self._log(level_value, message, args, **kwargs, stacklevel=2)

          method.__name__ = method_name
          return method

        setattr(logging.Logger, lower, _make_logger_method(level, lower))


_register_levels()


def _resolve_level(name):
  key = str(name).strip().lower()
  if key in _LEVEL_ALIASES:
    return _LEVEL_ALIASES[key]
  try:
    return int(name)
  except (TypeError, ValueError):
    raise ValueError(f"unknown log level {name!r}") from None


class Formatter(logging.Formatter):
  """`py_misc_utils.alog`-compatible formatter with compact headers.

  Header format: `LEVELYYMMDD HH:MM:SS.ffffff;PID;MODULE[;EXTRA...]`
  (e.g. `IN20261128 10:12:33.481002;4711;gateway`), one header per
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


def _apply_mod_levels(spec):
  """Apply `mod.name:level,other:debug1` overrides to module loggers."""
  if not spec:
    return
  for item in spec.split(","):
    item = item.strip()
    if not item:
      continue
    mod, sep, level_name = item.partition(":")
    if not sep or not mod:
      raise ValueError("--log_mod_levels entries must be `module:level`")
    logging.getLogger(mod).setLevel(_resolve_level(level_name))


def setup_logging(log_level="info",
                  log_file=None,
                  log_mod_levels=None,
                  emit_extra=None):
  """Install root handlers; returns the resolved root level (int).

  `emit_extra` is the `--log_emit_extra` list of LogRecord attribute
  names appended to each header (alog semantics), e.g. `["funcName"]`.
  """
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
  _apply_mod_levels(log_mod_levels)
  return level


class FailureTally:
  """Failure policy ledger: skip+warn+tally, non-zero exit.

  Indexing failures never crash the run; each one is logged as WARNING
  (or the configured level) and tallied so the CLI can exit non-zero.
  """

  def __init__(self, logger=None):
    self.logger = logger or logging.getLogger(__name__)
    self.failures = {}

  def record(self, what, detail):
    self.failures.setdefault(what, []).append(detail)
    # ERROR, not WARNING: anything recorded here flips the process exit
    # code to 1. A run that fails must say why at the strictest level a
    # caller may configure, otherwise `--log_level error` hides the only
    # diagnostic the operator gets.
    self.logger.error("failure[%s]: %s", what, detail)

  @property
  def total(self):
    return sum(len(v) for v in self.failures.values())

  def exit_code(self):
    return 1 if self.failures else 0
