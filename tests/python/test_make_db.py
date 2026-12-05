"""Tests for the Makefile dry-run generator (`make_db`) and dispatch.

Public-API only: `generate_make_db`, `generate_compile_db`, and the
`resolve_flag_source` wiring — no `_`-prefixed internals. The hermetic
tests drive everything through injected runner fakes; the two
integration tests run the real `make` and `compiledb` binaries and
skip when either is absent, so CI never fails on tooling.
"""

import os
import shutil
import subprocess

import pytest

from ai_librarian.parsing import compile_db, make_db


def _make_available():
  return shutil.which("make") is not None


def _compiledb_available():
  return shutil.which("compiledb") is not None


def _fake_runner(stdout, stderr=b"", reason=None, seen=None):
  """Build a runner fake capturing `(argv, cwd, env-ish calls)`."""

  def run(argv, cwd, timeout_s):
    if seen is not None:
      seen.append((argv, cwd, timeout_s))
    return stdout, stderr, reason

  return run


def _write(root, rel, content):
  path = os.path.join(root, rel)
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with open(path, "w", encoding="utf-8") as handle:
    handle.write(content)
  return path


def _entries(root, path):
  import json

  with open(path, encoding="utf-8") as handle:
    return json.load(handle)


# --------------------------------------------------------------- parser


def test_flat_project(tmp_path):
  stream = b"""make: Entering directory '/pkg'
cc -O2 -Iinclude -c main.c -o main.o
cc -O2 -Iinclude -c util.c -o util.o
cc -O2 -Iinclude -o prog main.o util.o
mkdir -p build
make: Leaving directory '/pkg'
"""
  path = make_db.generate_make_db(str(tmp_path), runner=_fake_runner(stream))
  assert path is not None
  entries = _entries(tmp_path, path)
  files = sorted(entry["file"] for entry in entries)
  assert files == ["main.c", "util.c"]
  assert all(entry["directory"] == "/pkg" for entry in entries)
  main = [entry for entry in entries if entry["file"] == "main.c"][0]
  assert main["arguments"] == ["cc", "-O2", "-Iinclude", "-c", "main.c", "-o", "main.o"]


def test_submake_directory_attribution(tmp_path):
  # compiledb-verified semantics: the nested `$(MAKE)` line executes
  # under -n and its Entering/Leaving markers re-scope the directory.
  stream = b"""make: Entering directory '/pkg'
cc -I. -c main.c -o main.o
make -C sub
make[1]: Entering directory '/pkg/sub'
cc -I.. -c sub.c -o sub.o
make[1]: Leaving directory '/pkg/sub'
make: Leaving directory '/pkg'
"""
  path = make_db.generate_make_db(str(tmp_path), runner=_fake_runner(stream))
  entries = _entries(tmp_path, path)
  by_file = {entry["file"]: entry["directory"] for entry in entries}
  assert by_file == {"main.c": "/pkg", "sub.c": "/pkg/sub"}


def test_cd_applies_to_line_only(tmp_path):
  stream = b"""make: Entering directory '/pkg'
cd gen && cc -I.. -c gen.c -o gen.o
cc -I. -c main.c -o main.o
"""
  path = make_db.generate_make_db(str(tmp_path), runner=_fake_runner(stream))
  entries = _entries(tmp_path, path)
  by_file = {entry["file"]: entry["directory"] for entry in entries}
  # `cd gen` scopes the first line; the second line is back in /pkg.
  assert by_file == {"gen.c": "/pkg/gen", "main.c": "/pkg"}


def test_noise_and_bare_cd_dropped(tmp_path):
  stream = b"""make: Entering directory '/pkg'
make: 'sub' is up to date.
make[1]: *** No rule to make target 'x'.  Stop.
cd gen
echo hello
cc -c -o main.o main.c
"""
  path = make_db.generate_make_db(str(tmp_path), runner=_fake_runner(stream))
  entries = _entries(tmp_path, path)
  assert [entry["file"] for entry in entries] == ["main.c"]


def test_dep_and_output_names_never_the_tu(tmp_path):
  stream = b"""make: Entering directory '/pkg'
cc -c main.c -o main.o -MF main.d -MT main.d -MJ main.json
cc -c -o gen/x.o src/x.cc
"""
  path = make_db.generate_make_db(str(tmp_path), runner=_fake_runner(stream))
  entries = _entries(tmp_path, path)
  files = [entry["file"] for entry in entries]
  assert files == ["main.c", "src/x.cc"]


def test_quoted_and_odd_argv(tmp_path):
  stream = b"""make: Entering directory '/pkg'
cc -DNAME=\"My Project\" -c 'we ird.c' -o 'we ird.o'
cc -c -o out.o "brack[1].cpp"
"""
  path = make_db.generate_make_db(str(tmp_path), runner=_fake_runner(stream))
  entries = _entries(tmp_path, path)
  files = sorted(entry["file"] for entry in entries)
  assert files == ["brack[1].cpp", "we ird.c"]
  odd = [entry for entry in entries if entry["file"] == "we ird.c"][0]
  assert "-DNAME=My Project" in odd["arguments"]


def test_unbalanced_quotes_dropped_soft(tmp_path):
  stream = b"""make: Entering directory '/pkg'
cc -c -o broken.o 'never-closed.c
cc -c -o ok.o ok.c
"""
  path = make_db.generate_make_db(str(tmp_path), runner=_fake_runner(stream))
  entries = _entries(tmp_path, path)
  assert [entry["file"] for entry in entries] == ["ok.c"]


def test_no_entries_returns_none(tmp_path):
  stream = b"make: *** No targets specified.  Stop.\n"
  assert make_db.generate_make_db(str(tmp_path), runner=_fake_runner(stream)) is None


def test_runner_crash_is_soft(tmp_path):

  def broken(argv, cwd, timeout_s):
    raise RuntimeError("boom")

  assert make_db.generate_make_db(str(tmp_path), runner=broken) is None


# ------------------------------------------------------------------ run


def test_timeout_maps_to_none(tmp_path):
  path = make_db.generate_make_db(str(tmp_path),
                                  runner=_fake_runner(None, None, "timeout after 1s"))
  assert path is None


def test_no_make_on_path(tmp_path):
  path = make_db.generate_make_db(str(tmp_path),
                                  runner=_fake_runner(None, None, "no make on PATH"))
  assert path is None


def test_partial_success_rc2_keeps_entries(tmp_path):
  stream = b"""make: Entering directory '/pkg'
cc -c ok.c -o ok.o
make: *** [rule] Error 2
make: Leaving directory '/pkg'
"""
  path = make_db.generate_make_db(str(tmp_path),
                                  runner=_fake_runner(stream, b"some error", "rc=2"))
  assert path is not None
  entries = _entries(tmp_path, path)
  assert [entry["file"] for entry in entries] == ["ok.c"]


def test_env_hardening(tmp_path):
  seen = []

  def run(argv, cwd, timeout_s):
    seen.append(argv)
    return b"cc -c main.c -o main.o\n", b"", None

  # Env hardening happens in _default_runner; inject via monkeypatching
  # is not possible without internals, so assert the argv contract and
  # let the real-make integration test cover env behavior.
  make_db.generate_make_db(str(tmp_path), runner=run)
  assert seen == [["make", "-Bnkw", "-j1", "--print-directory"]]


# ------------------------------------------------------------- dispatch


def test_dispatch_via_generate_compile_db(tmp_path):
  _write(tmp_path, "Makefile", "all:\n\tcc -c main.c -o main.o\n")
  _write(tmp_path, "main.c", "int main(void) { return 0; }\n")
  stream = b"""make: Entering directory '/pkg'
cc -c main.c -o main.o
"""
  seen = []

  def run(argv, cwd, timeout_s):
    seen.append((argv, cwd))
    return stream, b"", None

  path = compile_db.generate_compile_db(str(tmp_path), make_runner=run)
  assert path is not None
  assert seen == [(["make", "-Bnkw", "-j1",
                    "--print-directory"], os.path.realpath(str(tmp_path)))]
  entries = _entries(tmp_path, path)
  assert [entry["file"] for entry in entries] == ["main.c"]


def test_make_sentinel_prefers_cmake(tmp_path):
  # CMakeLists.txt beats Makefile in _GENERATORS order.
  _write(tmp_path, "CMakeLists.txt", "cmake_minimum_required(VERSION 3.16)\n")
  _write(tmp_path, "Makefile", "all:\n\tcc -c main.c -o main.o\n")
  called = []

  def cmake_run(argv, cwd, timeout_s):
    called.append(argv)
    return 0, b""  # the configure seam: (returncode, stderr)

  def make_run(argv, cwd, timeout_s):
    called.append(("make", argv))
    return b"", b"", None

  compile_db.generate_compile_db(str(tmp_path), runner=cmake_run, make_runner=make_run)
  # The cmake sentinel wins; the make dry run never ran.
  assert called == [[
      "cmake", "-S", ".", "-B", compile_db.SCRATCH_DIR_NAME,
      "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON"
  ]]


def test_resolve_flag_source_wiring(tmp_path):
  # The resolver consumes the make DB exactly like a cmake one: written
  # to the package root, loaded, anchored, grouped.
  _write(tmp_path, "inc/toolkit.h", "#pragma once\n")
  _write(tmp_path, "main.c", "#include \"toolkit.h\"\nint main(void) { return 0; }\n")
  _write(tmp_path, "Makefile", "all:\n\tcc -Iinc -c main.c -o main.o\n")
  stream = b"""make: Entering directory '/pkg'
cc -Iinc -c main.c -o main.o
"""
  path = compile_db.resolve_flag_source(
      str(tmp_path),
      mode="auto",
      generate=lambda root, timeout_s: make_db.generate_make_db(
          root, runner=_fake_runner(stream)))
  entries, source = path
  assert source.startswith("generated:")
  assert source.endswith("compile_commands.json")
  assert any("-Iinc" in entry["arguments"] for entry in entries)


# ------------------------------------------------- real make (skip-able)


@pytest.mark.skipif(not _make_available(), reason="make not installed")
def test_real_make_dry_run(tmp_path):
  _write(tmp_path, "main.c", "int main(void) { return 0; }\n")
  _write(tmp_path, "util.c", "int util(void) { return 1; }\n")
  _write(tmp_path, "sub/sub.c", "int sub(void) { return 2; }\n")
  _write(tmp_path, "sub/Makefile", """CC=cc
all: sub.o
sub.o: sub.c
\t$(CC) -I.. -c sub.c -o sub.o
""")
  _write(
      tmp_path, "Makefile", """CC=cc
all: prog sub
prog: main.o util.o
\t$(CC) -O2 -I. -o prog main.o util.o
%.o: %.c
\t$(CC) -O2 -I. -c $< -o $@
sub:
\t$(MAKE) -C sub
""")
  path = make_db.generate_make_db(str(tmp_path))
  assert path is not None
  entries = _entries(tmp_path, path)
  by_file = {entry["file"]: entry for entry in entries}
  # `file` stays directory-relative (compiledb-verified DB shape); the
  # sub directory is carried by the entry's `directory`.
  assert set(by_file) == {"main.c", "util.c", "sub.c"}
  assert by_file["sub.c"]["directory"] == os.path.join(os.path.realpath(str(tmp_path)),
                                                       "sub")
  # Nothing executed: no build artifacts anywhere.
  assert not (tmp_path / "main.o").exists()
  assert not (tmp_path / "build").exists()
  assert not (tmp_path / "sub" / "sub.o").exists()


@pytest.mark.skipif(not _make_available(), reason="make not installed")
def test_real_make_env_hardening(tmp_path, monkeypatch):
  _write(tmp_path, "main.c", "int main(void) { return 0; }\n")
  _write(tmp_path, "Makefile", "all:\n\tcc -c main.c -o main.o\n")
  # A hostile MAKEFLAGS must not leak into the dry run: --silent would
  # suppress every recipe line, emptying the DB. The runner strips it.
  monkeypatch.setenv("MAKEFLAGS", "--silent")
  path = make_db.generate_make_db(str(tmp_path))
  assert path is not None
  entries = _entries(tmp_path, path)
  assert [entry["file"] for entry in entries] == ["main.c"]


# ------------------------------------------- compiledb cross-validation


@pytest.mark.skipif(not (_make_available() and _compiledb_available()),
                    reason="make/compiledb not installed")
def test_compiledb_cross_validation(tmp_path):
  _write(tmp_path, "main.c", "int main(void) { return 0; }\n")
  _write(tmp_path, "sub/sub.c", "int sub(void) { return 2; }\n")
  _write(tmp_path, "sub/Makefile", """CC=cc
all: sub.o
sub.o: sub.c
\t$(CC) -I.. -c sub.c -o sub.o
""")
  _write(
      tmp_path, "Makefile", """CC=cc
all: prog sub
prog: main.o
\t$(CC) -O2 -I. -o prog main.o
%.o: %.c
\t$(CC) -O2 -I. -c $< -o $@
sub:
\t$(MAKE) -C sub
""")
  ours_path = make_db.generate_make_db(str(tmp_path))
  assert ours_path is not None
  ours = _entries(tmp_path, ours_path)
  theirs_path = os.path.join(str(tmp_path), "cdb-compiledb.json")
  with open(theirs_path, "w", encoding="utf-8") as handle:
    subprocess.run(["compiledb", "-n", "-o", "cdb-compiledb.json", "make"],
                   cwd=str(tmp_path),
                   check=True,
                   stdout=handle,
                   stderr=subprocess.PIPE,
                   timeout=120)
  theirs = _entries(tmp_path, theirs_path)
  norm_ours = {
      (os.path.normpath(e["directory"]), e["file"], tuple(e["arguments"])) for e in ours
  }
  norm_theirs = {(os.path.normpath(e["directory"]), e["file"], tuple(e["arguments"]))
                 for e in theirs}
  assert norm_ours == norm_theirs
