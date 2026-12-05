"""Tests for the compile_commands.json flag source (parent side).

Public-contract tests only: fingerprinting, the flag filter, DB
loading (both `arguments` and legacy `command`), grouping with the
representative set, generation against a fake runner (no real cmake in
unit tests), and the precedence resolver. The end-to-end real-cmake
path is covered by the e2e3 fixture suite.
"""

import json
import os

import pytest

from ai_librarian.parsing import compile_db


def _write(root, rel, content):
  path = os.path.join(root, rel)
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with open(path, "w", encoding="utf-8") as handle:
    handle.write(content)
  return path


def _db(root, entries, name="compile_commands.json"):
  return _write(root, name, json.dumps(entries))


def _ok_runner(returncode=0):
  """Fake configure run: writes the DB into the scratch dir on success."""

  def run(argv, cwd, timeout_s):
    assert timeout_s > 0
    if returncode == 0:
      scratch = os.path.join(cwd, compile_db.SCRATCH_DIR_NAME)
      _db(scratch, [{
          "directory": cwd,
          "arguments": ["clang++", "-std=c++17", "-I" + cwd, "-c", "a.cpp"],
          "file": "a.cpp",
      }])
      return 0, b""
    return returncode, b"configure exploded\n"

  return run


def _timeout_runner(argv, cwd, timeout_s):
  del argv, cwd, timeout_s
  return None, b"timed out"


# ---------------------------------------------------------------- filter


def test_resolve_flags_keeps_semantic_flags():
  argv = [
      "clang++", "-std=c++20", "-DFOO=1", "-I/work/inc", "-c", "-o", "a.o", "-g", "-O2",
      "-Werror", "-fsanitize=address", "-Wl,-rpath,/x", "-lm", "a.cpp"
  ]
  assert compile_db.resolve_flags(argv) == ("-std=c++20", "-DFOO=1", "-I/work/inc")


def test_resolve_flags_drops_dependency_file_names():
  argv = ["cc", "-c", "-MF", "a.d", "-MT", "a.o", "-MMD", "-MP", "a.cpp"]
  assert compile_db.resolve_flags(argv) == ()


def test_resolve_flags_handles_separated_forms():
  argv = [
      "clang++", "-D", "BAR=2", "-I", "/inc", "-isystem", "/sys", "-include",
      "prelude.h", "-std", "c++17", "-c", "t.cpp"
  ]
  # Separated forms stay verbatim (raw pairs) — the parser derives the
  # same semantics whether the build system glued or separated them.
  assert compile_db.resolve_flags(argv) == ("-D", "BAR=2", "-I", "/inc", "-isystem",
                                            "/sys", "-include", "prelude.h", "-std",
                                            "c++17")


def test_resolve_flags_keeps_fno_and_target():
  argv = [
      "clang++", "-fno-exceptions", "-target", "x86_64-linux-gnu", "-mavx2",
      "-nostdinc++", "t.cpp"
  ]
  assert compile_db.resolve_flags(argv) == ("-fno-exceptions", "-target",
                                            "x86_64-linux-gnu", "-mavx2", "-nostdinc++")


# ----------------------------------------------------------------- load


def test_load_accepts_legacy_command_form(tmp_path):
  path = _db(tmp_path, [{
      "directory": str(tmp_path),
      "command": "clang++ -DFROM_CMD=1 -c a.cpp",
      "file": "a.cpp",
  }])
  entries = compile_db.load_compile_db(path)
  assert entries[0]["arguments"] == ["clang++", "-DFROM_CMD=1", "-c", "a.cpp"]


def test_load_rejects_malformed_and_empty(tmp_path):
  assert compile_db.load_compile_db(_db(tmp_path, [])) is None
  broken = os.path.join(tmp_path, "broken.json")
  _write(tmp_path, "broken.json", "{not json")
  assert compile_db.load_compile_db(broken) is None
  assert compile_db.load_compile_db(os.path.join(tmp_path, "nope.json")) is None


# ------------------------------------------------------------- grouping


def _entries_for(root, specs):
  return [{
      "directory": str(root),
      "arguments": ["clang++", *flags, "-c", rel],
      "file": rel,
  } for rel, flags in specs]


def test_group_entries_representative_and_groups(tmp_path):
  entries = _entries_for(tmp_path, [
      ("a.cpp", ["-DA=1", "-I/inc"]),
      ("b.cpp", ["-DA=1", "-I/inc"]),
      ("c.cpp", ["-DB=2", "-I/other"]),
  ])
  file_flags, fallback = compile_db.group_entries(entries, str(tmp_path))
  assert file_flags == {
      "a.cpp": ("-DA=1", "-I/inc"),
      "b.cpp": ("-DA=1", "-I/inc"),
      "c.cpp": ("-DB=2", "-I/other"),
  }
  assert fallback == ("-DA=1", "-I/inc")


def test_group_entries_skips_foreign_tus(tmp_path):
  inside = _write(tmp_path, "sub/a.cpp", "int a;\n")
  entries = [{
      "directory": str(tmp_path),
      "arguments": ["clang++", "-DOUT=1", "-c", inside],
      "file": str(inside),
  }, {
      "directory": "/elsewhere",
      "arguments": ["clang++", "-DOUT=1", "-c", "sibling.cpp"],
      "file": "sibling.cpp",
  }]
  file_flags, _fallback = compile_db.group_entries(entries, str(tmp_path))
  assert file_flags == {"sub/a.cpp": ("-DOUT=1",)}


def test_build_flag_groups_wire_shape(tmp_path):
  entries = _entries_for(tmp_path, [
      ("a.cpp", ["-DA=1"]),
      ("b.cpp", ["-DA=1"]),
      ("c.cpp", ["-DB=2"]),
  ])
  groups = compile_db.build_flag_groups(entries, str(tmp_path))
  assert groups[0] == (("-DA=1",), ("a.cpp", "b.cpp"))
  assert groups[1] == (("-DB=2",), ("c.cpp",))
  assert groups[-1] == (("-DA=1",), ())  # representative/fallback group


def test_build_flag_groups_none_without_usable_db(tmp_path):
  groups = compile_db.build_flag_groups(_entries_for(tmp_path, []), str(tmp_path))
  assert groups is None


def test_group_entries_anchors_relative_include_dirs(tmp_path):
  # DB entries carry include dirs relative to their build `directory`;
  # the canonical (wire) flags must anchor them absolutely, in both the
  # separated (`-isystem dir`) and glued (`-Irel`) forms — without
  # mangling already-absolute values or re-gluing multi-char flags.
  build = os.path.join(str(tmp_path), "build")
  entries = [
      {
          "directory": build,
          "arguments": [
              "clang++", "-isystem", "system", "-Irel", "-isystem/rel2",
              "-I" + os.path.join(build, "abs"), "-c",
              os.path.join(str(tmp_path), "a.cpp")
          ],
          "file": os.path.join(str(tmp_path), "a.cpp"),
      },
  ]
  file_flags, fallback = compile_db.group_entries(entries, str(tmp_path))
  assert fallback == ("-isystem", os.path.join(build, "system"),
                      "-I" + os.path.join(build, "rel"), "-isystem/rel2",
                      "-I" + os.path.join(build, "abs"))


def test_group_cap_merges_tail_into_largest(tmp_path):
  entries = _entries_for(tmp_path, [(f"f{i}.cpp", [f"-DFLAG{i}=1"]) for i in range(6)])
  file_flags, fallback = compile_db.group_entries(entries, str(tmp_path), max_groups=2)
  assert len({tuple(file_flags[r]) for r in file_flags}) == 2
  assert fallback == ("-DFLAG0=1",)


# ----------------------------------------------------------- fingerprint


def test_fingerprint_stable_and_sensitive(tmp_path):
  _write(tmp_path, "CMakeLists.txt", "add_library(a a.cpp)\n")
  first = compile_db.fingerprint_build_defs(str(tmp_path))
  assert first is not None
  assert compile_db.fingerprint_build_defs(str(tmp_path)) == first
  _write(tmp_path, "CMakeLists.txt", "add_library(a a.cpp b.cpp)\n")
  assert compile_db.fingerprint_build_defs(str(tmp_path)) != first


def test_fingerprint_none_without_build_defs(tmp_path):
  assert compile_db.fingerprint_build_defs(str(tmp_path)) is None


def test_fingerprint_skips_hidden_dirs(tmp_path):
  _write(tmp_path, ".compile-db-scratch/CMakeLists.txt", "junk")
  assert compile_db.fingerprint_build_defs(str(tmp_path)) is None


# ------------------------------------------------------------ generation


def test_generate_writes_db_to_package_root(tmp_path):
  _write(tmp_path, "CMakeLists.txt", "project(x)\n")
  path = compile_db.generate_compile_db(str(tmp_path), runner=_ok_runner())
  assert path == os.path.join(tmp_path, "compile_commands.json")
  assert len(compile_db.load_compile_db(path)) == 1
  assert not os.path.exists(os.path.join(tmp_path, compile_db.SCRATCH_DIR_NAME))


def test_generate_soft_fails_on_tool_error(tmp_path):
  _write(tmp_path, "CMakeLists.txt", "project(x)\n")
  assert compile_db.generate_compile_db(str(tmp_path),
                                        runner=_ok_runner(returncode=2)) is None
  assert not os.path.exists(os.path.join(tmp_path, "compile_commands.json"))


def test_generate_soft_fails_when_tool_missing(tmp_path):
  # The soft-fail contract: a generator binary absent from PATH must
  # degrade to heuristic flags, never crash indexing.
  _write(tmp_path, "CMakeLists.txt", "project(x)\n")

  def missing_tool_runner(argv, cwd, timeout_s):
    del cwd, timeout_s
    raise FileNotFoundError(2, "No such file or directory", argv[0])

  assert compile_db.generate_compile_db(str(tmp_path),
                                        runner=missing_tool_runner) is None
  assert not os.path.exists(os.path.join(tmp_path, "compile_commands.json"))


def test_generate_soft_fails_on_timeout(tmp_path):
  _write(tmp_path, "CMakeLists.txt", "project(x)\n")
  assert compile_db.generate_compile_db(str(tmp_path),
                                        timeout_s=1,
                                        runner=_timeout_runner) is None
  assert not os.path.exists(os.path.join(tmp_path, "compile_commands.json"))


def test_generate_soft_fails_without_generator(tmp_path):
  assert compile_db.generate_compile_db(str(tmp_path), runner=_ok_runner()) is None


def _recording_runner(calls):
  """Fake converter: records argv, delegates the DB write to _ok_runner."""

  def runner(argv, cwd, timeout_s):
    calls.append(tuple(argv))
    return _ok_runner()(argv, cwd, timeout_s)

  return runner


def test_generate_bazel_workspace_via_converter(tmp_path):
  # MODULE.bazel workspace → kiron1/bazel-compile-commands, invoked
  # with `-o <scratch>/compile_commands.json`; the DB is harvested,
  # scratch-anchored paths rewritten, and the scratch dir removed.
  _write(tmp_path, "MODULE.bazel", 'module(name = "demo")\n')
  calls = []

  def converter_runner(argv, cwd, timeout_s):
    calls.append((tuple(argv), cwd, timeout_s))
    return _ok_runner()(argv, cwd, timeout_s)

  path = compile_db.generate_compile_db(str(tmp_path), runner=converter_runner)
  assert path == os.path.join(tmp_path, "compile_commands.json")
  argv, cwd, _timeout = calls[0]
  assert argv[0] == "bazel-compile-commands"
  # cwd is the package root, so the template's relative scratch path
  # is the right form for the converter.
  assert argv[-2:] == ("-o", ".compile-db-scratch/compile_commands.json")
  assert cwd == str(tmp_path)


def test_generate_workspaces_bazel_sentinel(tmp_path):
  # Legacy WORKSPACE / WORKSPACE.bazel sentinels route to the same
  # converter; a bare Makefile still soft-skips with no runner call.
  for sentinel in ("WORKSPACE", "WORKSPACE.bazel"):
    calls = []
    runner = _recording_runner(calls)

    assert compile_db.generate_compile_db(str(tmp_path),
                                          runner=runner) is None  # no sentinel yet
    _write(tmp_path, sentinel, 'workspace(name = "demo")\n')
    path = compile_db.generate_compile_db(str(tmp_path), runner=runner)
    assert path is not None
    assert calls and calls[0][0] == "bazel-compile-commands"
    os.remove(os.path.join(tmp_path, "compile_commands.json"))
    os.remove(os.path.join(tmp_path, sentinel))


def test_makefile_sentinel_soft_skips(tmp_path):
  _write(tmp_path, "GNUmakefile", "all:\n\ttrue\n")
  calls = []

  def unexpected_runner(argv, cwd, timeout_s):
    calls.append(tuple(argv))
    return _ok_runner()(argv, cwd, timeout_s)

  assert compile_db.generate_compile_db(str(tmp_path), runner=unexpected_runner) is None
  assert not calls  # no generator attempted for Make-only packages


def test_fingerprint_covers_bazel_build_defs(tmp_path):
  _write(tmp_path, "MODULE.bazel", 'module(name = "demo")\n')
  _write(tmp_path, "BUILD.bazel", 'cc_library(name = "a", srcs = ["a.cc"])\n')
  _write(tmp_path, "defs.bzl", "FLAGS = ['-DFOO']\n")
  first = compile_db.fingerprint_build_defs(str(tmp_path))
  assert first is not None
  _write(tmp_path, "defs.bzl", "FLAGS = ['-DBAR']\n")
  assert compile_db.fingerprint_build_defs(str(tmp_path)) != first


def test_generate_never_overwrites_existing_db_on_failure(tmp_path):
  existing = _db(tmp_path, [{
      "directory": str(tmp_path),
      "arguments": ["cc", "-c", "old.cpp"],
      "file": "old.cpp",
  }])
  before = open(existing, encoding="utf-8").read()
  assert compile_db.generate_compile_db(str(tmp_path),
                                        runner=_ok_runner(returncode=1)) is None
  assert open(existing, encoding="utf-8").read() == before


# ------------------------------------------------------------ precedence


def test_resolve_flag_source_discovery_first(tmp_path):
  path = _db(tmp_path, [{
      "directory": str(tmp_path),
      "arguments": ["clang++", "-DCOMMITTED=1", "-c", "a.cpp"],
      "file": "a.cpp",
  }])
  entries, source = compile_db.resolve_flag_source(str(tmp_path))
  assert entries and path in source


def test_resolve_flag_source_explicit_path_beats_discovery(tmp_path):
  _db(tmp_path, [{
      "directory": str(tmp_path),
      "arguments": ["clang++", "-c", "a.cpp"],
      "file": "a.cpp",
  }],
      name="build/compile_commands.json")
  explicit = _db(tmp_path, [{
      "directory": str(tmp_path),
      "arguments": ["clang++", "-DEXPLICIT=1", "-c", "a.cpp"],
      "file": "a.cpp",
  }],
                 name="custom.json")
  entries, source = compile_db.resolve_flag_source(str(tmp_path), mode=explicit)
  assert entries[0]["arguments"][1] == "-DEXPLICIT=1"
  assert source.startswith("explicit:")


def test_resolve_flag_source_generation_when_nothing_found(tmp_path):
  _write(tmp_path, "meson.build", "project('x')\n")
  calls = []

  def fake_generate(root, timeout_s):
    calls.append((root, timeout_s))
    _db(root, [{
        "directory": str(root),
        "arguments": ["clang++", "-DGEN=1", "-c", "a.cpp"],
        "file": "a.cpp",
    }])
    return os.path.join(root, "compile_commands.json")

  entries, source = compile_db.resolve_flag_source(str(tmp_path),
                                                   generate=fake_generate)
  assert calls and calls[0][1] == compile_db.DEFAULT_GENERATE_TIMEOUT_S
  assert source.startswith("generated:")
  assert entries is not None


def test_resolve_flag_source_off_disables_everything(tmp_path):
  _write(tmp_path, "CMakeLists.txt", "project(x)\n")
  _db(tmp_path, [{
      "directory": str(tmp_path),
      "arguments": ["clang++", "-c", "a.cpp"],
      "file": "a.cpp",
  }])
  assert compile_db.resolve_flag_source(str(tmp_path), mode="off") == (None, None)


def test_resolve_flag_source_unusable_db_falls_through(tmp_path):
  _write(tmp_path, "CMakeLists.txt", "project(x)\n")
  _db(tmp_path, [{
      "directory": "/elsewhere",
      "arguments": ["clang++", "-c", "foreign.cpp"],
      "file": "foreign.cpp",
  }])
  assert compile_db.resolve_flag_source(str(tmp_path), mode="auto") == (None, None)


# ------------------------------------------------- degradation reporting


def _record(reasons):
  return lambda reason, detail: reasons.append((reason, detail))


def test_resolve_flag_source_no_degradation_on_success(tmp_path):
  _write(tmp_path, "a.cpp", "int a_fn() { return 1; }\n")
  _db(tmp_path, [{
      "directory": str(tmp_path),
      "arguments": ["clang++", "-c", "a.cpp"],
      "file": "a.cpp",
  }])
  reasons = []
  entries, source = compile_db.resolve_flag_source(str(tmp_path),
                                                   mode="auto",
                                                   on_degradation=_record(reasons))
  assert source == f"discovered:{os.path.join(str(tmp_path), 'compile_commands.json')}"
  assert reasons == []


def test_resolve_flag_source_generate_failed_reported(tmp_path):
  reasons = []
  entries, source = compile_db.resolve_flag_source(
      str(tmp_path),
      mode="auto",
      generate=lambda root, timeout_s: None,
      on_degradation=_record(reasons))
  assert (entries, source) == (None, None)
  assert reasons == [("generate-failed", os.path.realpath(str(tmp_path)))]


def test_resolve_flag_source_no_entries_reported_for_foreign_output(tmp_path):
  scratch = os.path.join(tmp_path, compile_db.SCRATCH_DIR_NAME)
  produced = os.path.join(scratch, "compile_commands.json")

  def fake_generate(root, timeout_s):
    os.makedirs(scratch, exist_ok=True)
    _db(scratch, [{
        "directory": "/elsewhere",
        "arguments": ["clang++", "-c", "foreign.cpp"],
        "file": "foreign.cpp",
    }])
    return produced

  reasons = []
  entries, source = compile_db.resolve_flag_source(str(tmp_path),
                                                   mode="auto",
                                                   generate=fake_generate,
                                                   on_degradation=_record(reasons))
  assert (entries, source) == (None, None)
  assert reasons == [("no-entries", produced)]


def test_resolve_flag_source_load_failed_reported_for_broken_explicit(tmp_path):
  broken = _write(tmp_path, "broken.json", "{not json")
  reasons = []
  entries, source = compile_db.resolve_flag_source(str(tmp_path),
                                                   mode=broken,
                                                   on_degradation=_record(reasons))
  assert (entries, source) == (None, None)
  assert reasons == [("load-failed", broken)]


def test_resolve_flag_source_discovery_miss_without_generator(tmp_path):
  # mode="auto" with no build-definition files (no generator): nothing
  # was produced, so the generation stage reports `generate-failed`
  # (a missing discovered DB is the expected no-DB baseline, not a
  # degradation worth reporting on its own).
  _write(tmp_path, "a.cpp", "int a_fn() { return 1; }\n")
  reasons = []
  entries, source = compile_db.resolve_flag_source(
      str(tmp_path),
      mode="auto",
      generate=lambda root, timeout_s: None,
      on_degradation=_record(reasons))
  assert (entries, source) == (None, None)
  assert reasons == [("generate-failed", os.path.realpath(str(tmp_path)))]


def test_resolve_flag_source_no_degradation_callback_is_optional(tmp_path):
  _write(tmp_path, "a.cpp", "int a_fn() { return 1; }\n")
  _db(tmp_path, [{
      "directory": str(tmp_path),
      "arguments": ["clang++", "-c", "a.cpp"],
      "file": "a.cpp",
  }])
  entries, source = compile_db.resolve_flag_source(str(tmp_path), mode="auto")
  assert source.startswith("discovered:")


def test_build_flag_groups_reports_groups_capped(tmp_path):
  entries = _entries_for(tmp_path, [(f"f{i}.cpp", [f"-DFLAG{i}=1"]) for i in range(6)])
  reasons = []
  groups = compile_db.build_flag_groups(entries,
                                        str(tmp_path),
                                        max_groups=2,
                                        on_degradation=_record(reasons))
  assert groups is not None  # capped, not failed
  assert len(groups) == 3  # two file groups + the representative
  assert reasons == [("groups-capped", "4 groups merged into the largest beyond cap 2")]


def test_build_flag_groups_no_degradation_within_budget(tmp_path):
  entries = _entries_for(tmp_path, [("a.cpp", ["-DA=1"]), ("b.cpp", ["-DB=1"])])
  reasons = []
  groups = compile_db.build_flag_groups(entries,
                                        str(tmp_path),
                                        on_degradation=_record(reasons))
  assert groups is not None
  assert reasons == []


def test_build_flag_groups_reports_no_entries_for_foreign_db(tmp_path):
  entries = [{
      "directory": "/elsewhere",
      "arguments": ["clang++", "-c", "foreign.cpp"],
      "file": "foreign.cpp",
  }]
  reasons = []
  assert compile_db.build_flag_groups(entries,
                                      str(tmp_path),
                                      on_degradation=_record(reasons)) is None
  assert reasons == [("no-entries", "entries=1")]


if __name__ == "__main__":  # pragma: no cover
  raise SystemExit(pytest.main([__file__]))
