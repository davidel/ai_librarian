"""Tests for the CMake configure-env lever (`parsing.cmake_env`).

Public-contract tests only: env-mapping computation (FetchContent
source dirs + stub-config prefix), stub materialization, the schema
digest, and the `generate_compile_db(env=...)` forwarding against a
recording fake runner (no real cmake in unit tests — the e2e path is
the probe-validated live run). The 3-arg runner fake contract is a
public seam: env is passed as a keyword only when non-empty.
"""

import json
import os

import pytest

from ai_librarian.parsing.cpp import cmake_env, compile_db


def _write(root, rel, content):
  path = os.path.join(root, rel)
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with open(path, "w") as fh:
    fh.write(content)


def _env_root(tmp_path):
  """An env root with two provisioned providers."""
  root = os.path.join(str(tmp_path), "env")
  _write(root, "src/pybind11/CMakeLists.txt", "project(pybind11)\n")
  _write(root, "src/dcpl/CMakeLists.txt", "project(dcpl)\n")
  _write(root, "src/dcpl/include/dcpl.h", "#pragma once\n")
  return root


def test_compute_cmake_env_empty_without_root(tmp_path):
  assert cmake_env.compute_cmake_env("") == {}
  assert cmake_env.compute_cmake_env(None) == {}
  assert cmake_env.compute_cmake_env(os.path.join(str(tmp_path), "nope")) == {}


def test_compute_cmake_env_fetchcontent_for_declared_present_only(tmp_path):
  root = _env_root(tmp_path)
  env = cmake_env.compute_cmake_env(
      root, {
          "dcpl": "https://example.invalid/dcpl.git",
          "absent": "https://example.invalid/absent.git"
      })
  assert env == {"FETCHCONTENT_SOURCE_DIR_DCPL": os.path.join(root, "src", "dcpl")}


def test_compute_cmake_env_stub_prefix_lists_all_children(tmp_path):
  root = _env_root(tmp_path)
  stub_prefix = os.path.join(str(tmp_path), "stubs")
  env = cmake_env.compute_cmake_env(root, stub_prefix=stub_prefix)
  assert env == {"CMAKE_PREFIX_PATH": stub_prefix}
  for name in ("pybind11", "dcpl"):
    config = os.path.join(stub_prefix, f"{name}Config.cmake")
    with open(config) as fh:
      text = fh.read()
    assert f'add_subdirectory("{os.path.join(root, "src", name)}"' in text


def test_materialize_stub_prefix_empty_without_src(tmp_path):
  root = os.path.join(str(tmp_path), "env")
  os.makedirs(root)
  written = cmake_env.materialize_stub_prefix(root,
                                              os.path.join(str(tmp_path), "stubs"))
  assert written == ()
  # Files (not dirs) under src/ never get stubs.
  _write(root, "src/README.txt", "hi\n")
  written = cmake_env.materialize_stub_prefix(root,
                                              os.path.join(str(tmp_path), "stubs"))
  assert written == ()


def test_materialize_stub_prefix_is_idempotent(tmp_path):
  root = _env_root(tmp_path)
  stub_prefix = os.path.join(str(tmp_path), "stubs")
  first = cmake_env.materialize_stub_prefix(root, stub_prefix)
  snapshot = {}
  for path in first:
    with open(path, "rb") as fh:
      snapshot[path] = fh.read()
  second = cmake_env.materialize_stub_prefix(root, stub_prefix)
  assert second == first
  for path, content in snapshot.items():
    with open(path, "rb") as fh:
      assert fh.read() == content


def test_env_digest_stability_and_sensitivity():
  assert cmake_env.env_digest({}) == ""
  env = {"B": "2", "A": "1"}
  assert cmake_env.env_digest(env) == cmake_env.env_digest({"A": "1", "B": "2"})
  assert cmake_env.env_digest(env) != cmake_env.env_digest({"A": "1", "B": "3"})
  assert cmake_env.env_digest(env) != cmake_env.env_digest({"A": "1"})


def _recording_runner(calls):
  """Fake configure runner: records kwargs, 'configures' successfully.

  Writes a minimal compile DB into the scratch dir so generation
  completes; the entry file must be a package file.
  """

  def runner(argv, cwd, timeout_s, **kwargs):
    calls.append(kwargs)
    scratch = os.path.join(cwd, compile_db.SCRATCH_DIR_NAME)
    _write(
        scratch, "compile_commands.json",
        json.dumps([{
            "directory": cwd,
            "arguments": ["c++", "-c", "a.cpp"],
            "file": "a.cpp",
        }]))
    return 0, b""

  return runner


def test_generate_compile_db_forwards_env_to_runner(tmp_path):
  root = os.path.join(str(tmp_path), "ws")
  _write(root, "CMakeLists.txt", "cmake_minimum_required(VERSION 3.15)\n")
  _write(root, "a.cpp", "int a_fn() { return 1; }\n")
  calls = []
  path = compile_db.generate_compile_db(root,
                                        runner=_recording_runner(calls),
                                        env={"CMAKE_PREFIX_PATH": "/stubs"})
  assert path is not None
  assert calls == [{"env": {"CMAKE_PREFIX_PATH": "/stubs"}}]


def test_generate_compile_db_without_env_keeps_three_arg_call(tmp_path):
  root = os.path.join(str(tmp_path), "ws")
  _write(root, "CMakeLists.txt", "cmake_minimum_required(VERSION 3.15)\n")
  _write(root, "a.cpp", "int a_fn() { return 1; }\n")
  calls = []

  def strict_runner(argv, cwd, timeout_s):
    calls.append((argv, cwd, timeout_s))
    scratch = os.path.join(cwd, compile_db.SCRATCH_DIR_NAME)
    _write(
        scratch, "compile_commands.json",
        json.dumps([{
            "directory": cwd,
            "arguments": ["c++", "-c", "a.cpp"],
            "file": "a.cpp",
        }]))
    return 0, b""

  path = compile_db.generate_compile_db(root, runner=strict_runner)
  assert path is not None
  assert len(calls) == 1


if __name__ == "__main__":  # pragma: no cover
  raise SystemExit(pytest.main([__file__]))
