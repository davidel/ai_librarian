"""Tests for the alog-style logging setup."""

import logging
import os
import re

import pytest

from ai_librarian.logging_setup import (
    DEBUG0,
    DEBUG1,
    EXTENDED_LEVELS,
    SPAM,
    VERBOSE,
    Formatter,
    setup_logging,
)


@pytest.fixture(autouse=True)
def _reset_root_logger():
  yield
  for handler in list(logging.getLogger().handlers):
    logging.getLogger().removeHandler(handler)


def test_extended_levels_match_alog_values():
  assert EXTENDED_LEVELS == {
      "SPAM": 8,
      "VERBOSE": 9,
      "DEBUG0": 11,
      "DEBUG1": 12,
      "DEBUG2": 13,
      "DEBUG3": 14,
  }
  # alog numeric levels: SPAM=8, VERBOSE=9 sit below DEBUG=10;
  # DEBUG0..3 (11..14) sit between DEBUG=10 and INFO=20.
  assert SPAM < VERBOSE < logging.DEBUG < DEBUG0 < logging.INFO
  assert EXTENDED_LEVELS["DEBUG3"] == logging.DEBUG + 4


def test_formatter_header_shape():
  formatter = Formatter()
  record = logging.LogRecord(name="ai_librarian.storage",
                             level=logging.INFO,
                             pathname=__file__,
                             lineno=1,
                             msg="indexed %d symbols",
                             args=(42,),
                             exc_info=None)
  # MODULE is the *caller* module (alog semantics), i.e. this test file.
  line = formatter.format(record)
  assert line == (f"IN{formatter.formatTime(record)};{os.getpid()};test_logging_setup"
                  ": indexed 42 symbols")
  assert re.match(r"^IN\d{8} \d{2}:\d{2}:\d{2}\.\d{6};\d+;test_logging_setup", line)


def test_formatter_multiline_repeats_header():
  formatter = Formatter()
  record = logging.LogRecord(name="mod",
                             level=logging.WARNING,
                             pathname=__file__,
                             lineno=1,
                             msg="line one\nline two",
                             args=None,
                             exc_info=None)
  lines = formatter.format(record).split("\n")
  assert len(lines) == 2
  header, _ = lines[0].split(": ", 1)
  header2, _ = lines[1].split(": ", 1)
  assert header == header2


def test_formatter_emit_extra_appends_fields():
  formatter = Formatter(emit_extra=["funcName"])
  record = logging.LogRecord(name="mod",
                             level=logging.DEBUG,
                             pathname=__file__,
                             lineno=1,
                             msg="hi",
                             args=None,
                             exc_info=None,
                             func="worker")
  line = formatter.format(record)
  assert ";worker" in line
  assert re.match(r"^DE\d{8} .*;\d+;test_logging_setup;worker: hi$", line)


def test_setup_logging_stderr_header():
  import io
  stream = io.StringIO()
  level = setup_logging(log_level="debug1")
  assert level == DEBUG0 + 1
  logger = logging.getLogger("ai_librarian.probe")
  handler = logging.StreamHandler(stream)
  handler.setFormatter(Formatter())
  logger.addHandler(handler)
  logger.log(DEBUG1, "hello %s", "world")
  out = stream.getvalue().strip()
  assert re.match(
      r"^D1\d{8} \d{2}:\d{2}:\d{2}\.\d{6};\d+;test_logging_setup"
      ": hello world$", out)


def test_setup_logging_respects_mod_levels():
  setup_logging(log_level="warning", log_mod_levels="ai_librarian.probe:debug0")
  loud = logging.getLogger("ai_librarian.probe")
  quiet = logging.getLogger("ai_librarian.other")
  assert loud.level == DEBUG0
  # Loggers without an explicit mod-level inherit the root level.
  assert quiet.level == logging.NOTSET
  assert loud.isEnabledFor(DEBUG0)
  assert not quiet.isEnabledFor(logging.INFO)
