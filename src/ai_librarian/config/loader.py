"""load_config: the defaults < file < env < overrides orchestrator."""

import copy
import os

from ai_librarian.config.defaults import DEFAULTS
from ai_librarian.config.errors import ConfigError
from ai_librarian.config.materialize import _materialize
from ai_librarian.config.source import (
    _deep_merge,
    _env_overrides_tree,
    _materialize_env_tree,
    _read_config_file,
    _validate_known_keys,
)


def load_config(path=None, environ=None, overrides=None):
  """Load configuration: defaults < file < env < explicit overrides.

  `path` selects a TOML/YAML file; `environ` defaults to `os.environ`;
  `overrides` is a raw nested dict (CLI flags) applied last.
  """
  environ = os.environ if environ is None else environ
  raw = copy.deepcopy(DEFAULTS)
  if path is not None:
    file_data = _read_config_file(path)
    if not isinstance(file_data, dict):
      raise ConfigError("Config root must be a mapping")
    _deep_merge(raw, file_data)
  _deep_merge(raw, _materialize_env_tree(_env_overrides_tree(environ)))
  if overrides:
    _deep_merge(raw, overrides)
  _validate_known_keys(raw)
  return _materialize(raw, environ)
