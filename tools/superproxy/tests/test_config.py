"""Registry, handler contract, and logging-format tests (no server)."""

import logging
import re

import pytest
import superproxy.handlers
import superproxy.logging_setup
from superproxy.handler import Handler
from superproxy.logging_setup import (
    _LEVEL_ALIASES,
    _SHORT_LEVEL_IDS,
    DEBUG1,
    SPAM,
    Formatter,
    setup_logging,
)
from superproxy.registry import build_registry, register, unregister

assert superproxy.handlers.HANDLERS_LOADED

_REGISTERED = []


@pytest.fixture(autouse=True)
def _registered_handlers():
  yield
  for name in _REGISTERED:
    unregister(name)
  _REGISTERED.clear()


def _mk_handler(name, upstream="https://x.example", auth_env="K_X"):

  class _H(Handler):
    pass

  _H.NAME = name
  _H.UPSTREAM = upstream
  _H.AUTH_ENV = auth_env
  _H.ALLOWED = (("/p", ("POST",)),)
  _H.TIMEOUT = (1.0, 2.0)
  registered = register(_H)
  _REGISTERED.append(registered.NAME)
  return registered


def test_register_rejects_duplicate_names():
  _mk_handler("dup-test")
  # The helper registers internally, so a second build of the same
  # name raises from register() before returning.
  with pytest.raises(ValueError):
    _mk_handler("dup-test")


def test_register_rejects_empty_name():

  class _NoName(Handler):
    pass

  with pytest.raises(ValueError):
    register(_NoName)


def test_build_registry_splits_enabled_and_disabled():
  _mk_handler("cfg-with", auth_env="K_CFG_WITH")
  _mk_handler("cfg-without", auth_env="K_CFG_WITHOUT")
  enabled, disabled = build_registry({"K_CFG_WITH": "k1"})
  assert "cfg-with" in enabled
  assert enabled["cfg-with"].enabled()
  reasons = dict(disabled)
  assert "cfg-without" in reasons
  assert "K_CFG_WITHOUT" in reasons["cfg-without"]


def test_handler_allows_is_exact_path_and_method():
  h = _mk_handler("exact")({"K_X": "k"})
  assert h.allows("/p", "POST")
  assert not h.allows("/p", "GET")
  assert not h.allows("/p/extra", "POST")
  assert not h.allows("/other", "POST")


def test_build_upstream_request_appends_path_and_injects_auth():
  h = _mk_handler("build")({"K_X": "sekret"})
  method, url, headers, content = h.build_upstream_request("POST", "/p", b'{"a": 1}',
                                                           "application/json")
  assert method == "POST"
  assert url == "https://x.example/p"
  assert headers["Authorization"] == "Bearer sekret"
  assert headers["Content-Type"] == "application/json"
  assert content == b'{"a": 1}'


def test_build_upstream_request_get_has_no_content_type():
  h = _mk_handler("buildget")({"K_X": "sekret"})
  method, url, headers, content = h.build_upstream_request("GET", "/p", None, None)
  assert method == "GET"
  assert "Content-Type" not in headers
  assert content is None


def test_disabled_handler_reports_missing_env():
  h = _mk_handler("off")({})
  assert not h.enabled()
  assert "K_X" in h.disabled_reason()


# ------------------------------------------------------------ logging ----


def test_extended_levels_are_registered():
  setup_logging(log_level="info")
  for name in ("SPAM", "VERBOSE", "DEBUG0", "DEBUG1"):
    assert logging.getLevelName(getattr(superproxy.logging_setup, name)) == name


def test_level_aliases_and_short_ids():
  assert _LEVEL_ALIASES["info"] == logging.INFO
  assert _LEVEL_ALIASES["debug1"] == DEBUG1
  assert _LEVEL_ALIASES["spam"] == SPAM
  assert _SHORT_LEVEL_IDS[SPAM] == "SP"
  assert _SHORT_LEVEL_IDS[logging.WARNING] == "WA"


def _record(level=logging.INFO, msg="hello", module_path="x/app.py"):
  record = logging.LogRecord(name="superproxy.app",
                             level=level,
                             pathname=module_path,
                             lineno=1,
                             msg=msg,
                             args=(),
                             exc_info=None)
  record.created = 1700000000.481002
  return record


def test_formatter_header_structure():
  fmt = Formatter()
  header = fmt.make_header(_record())
  # IN + YYYYMMDD HH:MM:SS.ffffff ; PID ; module — structure only, the
  # exact wall-clock depends on the local timezone.
  assert re.fullmatch(r"IN\d{8} \d{2}:\d{2}:\d{2}\.\d{6};\d+;app", header)


def test_formatter_multiline_messages_repeat_header():
  fmt = Formatter()
  lines = fmt.format(_record(msg="l1\nl2")).split("\n")
  assert len(lines) == 2
  for line in lines:
    assert re.match(r"IN\d{8} \d{2}:\d{2}:\d{2}\.\d{6};\d+;app: l", line)
  assert lines[0].endswith("l1")
  assert lines[1].endswith("l2")


def test_formatter_short_level_ids():
  fmt = Formatter()
  assert fmt.make_header(_record(level=SPAM)).startswith("SP")
  assert fmt.make_header(_record(level=DEBUG1)).startswith("D1")
  assert fmt.make_header(_record(level=logging.WARNING)).startswith("WA")


def test_setup_logging_installs_stderr_handlers_by_default():
  level = setup_logging(log_level="debug1")
  assert level == DEBUG1
  root = logging.getLogger()
  assert root.level == DEBUG1
  assert root.handlers
  for handler in root.handlers:
    assert isinstance(handler, logging.StreamHandler)
    assert isinstance(handler.formatter, Formatter)


def test_main_list_handlers_prints_env_state(capsys):
  from superproxy.app import main

  exit_code = main(["--list-handlers"])
  captured = capsys.readouterr()
  assert exit_code == 0
  # With no keys in the test environment every handler is disabled and
  # names its missing variable.
  assert "disabled: serper" in captured.out
  assert "SERPER_API_KEY" in captured.out
  assert "enabled:" not in captured.out


def test_main_list_handlers_shows_enabled_with_key(capsys, monkeypatch):
  from superproxy.app import main

  monkeypatch.setenv("SERPER_API_KEY", "k")
  assert main(["--list-handlers"]) == 0
  captured = capsys.readouterr()
  assert "enabled:  serper" in captured.out


def test_setup_logging_log_file_gets_formatted_records(tmp_path):
  log_path = tmp_path / "superproxy.log"
  setup_logging(log_level="info", log_file=str(log_path))
  logging.getLogger("superproxy.app").info("file line")
  for handler in logging.getLogger().handlers:
    handler.flush()
  content = log_path.read_text()
  assert "file line" in content
  assert re.search(r"^IN\d{8} \d{2}:\d{2}:\d{2}\.\d{6};\d+;\w+: file line$", content,
                   re.M)
