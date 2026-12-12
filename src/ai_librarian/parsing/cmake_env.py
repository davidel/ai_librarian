"""CMake configure environment derived from the environment folder.

Part B Phase 2 follow-up (the "configure-env lever"): packages whose
CMake configure needs env-folder providers fail outright today
(`Unknown CMake command "pybind11_add_module"`), so no
`compile_commands.json` is ever generated and the parse falls back to
heuristic flags. Two env levers make the unmodified configure succeed
(probe-verified against fast_tree + pybind11/Eigen/dcpl trees):

1. ``FETCHCONTENT_SOURCE_DIR_<NAME>`` per declared repository whose
   checkout is present under ``<env root>/src/<name>`` — `FetchContent`
   skips the download and builds the local tree. Applies to packages
   that `FetchContent_MakeAvailable` the dependency.
2. A generated stub-config prefix on ``CMAKE_PREFIX_PATH``: for every
   present ``src/`` child, a ``<name>Config.cmake`` stub that
   ``add_subdirectory``s the source tree. Applies to packages that
   `find_package(<name> CONFIG)` it — raw source checkouts ship
   ``*.cmake.in`` templates, not usable configs, so a bare prefix
   entry never satisfies config-mode search.

Both levers are inert when no environment root is configured: the
returned mapping is empty and the subprocess inherits the parent
environment unchanged, preserving prior behavior exactly.
"""

import hashlib
import os

#: Stub-config template validated by the Step-0 probe: a config-mode
#: ``find_package`` lands here, and the config file builds the source
#: tree in-place (the same mechanism FetchContent uses internally).
_STUB_CONFIG = """\
cmake_minimum_required(VERSION 3.15)
project({name}_stub NONE)
add_subdirectory("{source_dir}" {name}-build)
"""


def _src_children(root):
  """Sorted ``(name, path)`` for directories under ``<root>/src``."""
  src_root = os.path.join(root, "src")
  if not os.path.isdir(src_root):
    return ()
  children = []
  for name in sorted(os.listdir(src_root)):
    path = os.path.join(src_root, name)
    if os.path.isdir(path):
      children.append((name, path))
  return tuple(children)


def materialize_stub_prefix(src_root, stub_prefix):
  """Write one ``<name>Config.cmake`` stub per ``src/`` child.

  Returns the sorted tuple of generated config paths (empty when the
  env root has no ``src/`` children). Regenerating is idempotent:
  identical inputs produce identical files, so the prefix can be
  refreshed on every run cheaply.
  """
  written = []
  for name, source_dir in _src_children(src_root):
    config_path = os.path.join(stub_prefix, f"{name}Config.cmake")
    os.makedirs(stub_prefix, exist_ok=True)
    with open(config_path, "w") as fh:
      fh.write(_STUB_CONFIG.format(name=name, source_dir=source_dir))
    written.append(config_path)
  return tuple(written)


def compute_cmake_env(root, declared_repositories=None, stub_prefix=None):
  """Environment mapping for the CMake configure subprocess.

  Args:
    root: environment-folder root (``""``/``None`` → empty mapping).
    declared_repositories: ``{name: url}`` from the package manifests
      (CMake ``FetchContent_Declare`` today); only names with a
      present ``src/`` checkout contribute a
      ``FETCHCONTENT_SOURCE_DIR_<NAME>`` entry.
    stub_prefix: directory receiving the generated stub configs;
      ``CMAKE_PREFIX_PATH`` is set to it only when at least one stub
      was written. ``None`` skips the stub lever.

  Returns:
    ``dict`` of env-var name → value; empty when ``root`` is unset or
    holds no providers. An empty mapping means "inherit the parent
    environment unchanged".
  """
  if not root:
    return {}
  # Absolute: the configure subprocess runs with cwd=<workspace>, so
  # relative provider paths in the env would silently miss.
  root = os.path.abspath(root)
  env = {}
  children = dict(_src_children(root))
  for name in declared_repositories or ():
    if name in children:
      env["FETCHCONTENT_SOURCE_DIR_" + name.upper()] = children[name]
  prefixes = []
  if stub_prefix is not None:
    written = materialize_stub_prefix(root, stub_prefix)
    if written:
      prefixes.append(stub_prefix)
  # Build-method installs land under `cmake/<name>`; each is a real
  # CMake package prefix `find_package(<name>)` can resolve.
  built_root = os.path.join(root, "cmake")
  if os.path.isdir(built_root):
    for entry in sorted(os.listdir(built_root)):
      child = os.path.join(built_root, entry)
      if os.path.isdir(child):
        prefixes.append(child)
  if prefixes:
    env["CMAKE_PREFIX_PATH"] = os.pathsep.join(prefixes)
  return env


def env_digest(env):
  """Stable short digest over a mapping's sorted ``name=value`` pairs.

  Mirrors the Phase-2 ``flags_schema`` digest convention: first 8 hex
  chars of SHA-1. An empty mapping digests to the empty-string SHA-1,
  which callers treat as "no env contribution" and skip.
  """
  if not env:
    return ""
  payload = "\n".join(f"{name}={env[name]}" for name in sorted(env))
  return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:8]
