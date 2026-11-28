"""Observability setup (plan §5.7, §2.5–§2.7).

One module consumed by CLI and MCP entrypoints: installs the compact
Google-style formatter and the extended levels (SPAM=8, VERBOSE=9,
DEBUG0..DEBUG3=11..14), honors
`--log_level/--log_file/--log_mod_levels/--log_emit_extra`, and defaults
to **stderr** — which enforces the MCP stdio rule (stdout is reserved
for tool payloads) by construction.
"""

import logging
import sys

__all__ = [
    "SPAM",
    "VERBOSE",
    "DEBUG0",
    "DEBUG1",
    "DEBUG2",
    "DEBUG3",
    "EXTENDED_LEVELS",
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


def _register_levels():
  """Idempotently register the extended levels on the logging module."""
  for name, level in EXTENDED_LEVELS.items():
    lower = name.lower()
    if not hasattr(logging, level.__name__ if False else name):
      logging.addLevelName(level, name)
      setattr(logging, name, level)
      if not hasattr(logging, lower):

        def _make_logger_method(level_value, method_name):

          def method(self, message, *args, **kwargs):
            if self.isEnabledFor(level_value):
              self._log(level_value, message, args, **kwargs)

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


class _CompactFormatter(logging.Formatter):
  """Compact Google-style formatter: `MMDD hh:mm:ss LEVEL module: msg`."""

  def format(self, record):
    stamp = self.formatTime(record, "%m%d %H:%M:%S")
    return f"{stamp} {record.levelname} {record.name}: {record.getMessage()}"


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
                  emit_extra=False):
  """Install root handlers; returns the resolved root level (int)."""
  level = _resolve_level(log_level)
  if not emit_extra and level not in (logging.DEBUG,) and level < logging.INFO:
    # Extra-verbose levels require --log_emit_extra to avoid surprises.
    level = max(level, logging.INFO)
  root = logging.getLogger()
  root.setLevel(level)
  for handler in list(root.handlers):
    root.removeHandler(handler)
  formatter = _CompactFormatter()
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
  """Failure policy ledger (§2.7): skip+warn+tally, non-zero exit.

  Indexing failures never crash the run; each one is logged as WARNING
  (or the configured level) and tallied so the CLI can exit non-zero.
  """

  def __init__(self, logger=None):
    self.logger = logger or logging.getLogger(__name__)
    self.failures = {}

  def record(self, what, detail):
    self.failures.setdefault(what, []).append(detail)
    self.logger.warning("failure[%s]: %s", what, detail)

  @property
  def total(self):
    return sum(len(v) for v in self.failures.values())

  def exit_code(self):
    return 1 if self.failures else 0
