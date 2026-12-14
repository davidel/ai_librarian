"""Tests for the single-session clang extraction engine (R3 Phase A).

These exercise the public ``parse_package`` contract only — no poking
at module internals. Fixtures are real C++ packages on tmp paths; the
bundled libclang is a sanctioned test dependency (see
``test_cpp_clang_ng_backend.py``).
"""

import os

import pytest

from ai_librarian.parsing.cpp.clang_ng_backend import ClangUnavailable
from ai_librarian.parsing.cpp.clang_plan import umbrella_candidates
from ai_librarian.parsing.cpp.clang_session import ClangSession


def _write(tmp_path, rel, content):
  target = tmp_path / rel
  target.parent.mkdir(parents=True, exist_ok=True)
  target.write_text(content)
  return rel


@pytest.fixture(scope="module")
def clang():
  """One ClangSession per module, constructed by the test itself."""
  session = ClangSession()
  try:
    session.toolchain_prefix()
  except ClangUnavailable as exc:
    pytest.skip(f"libclang unavailable: {exc}")
  return session


def test_toolchain_prefix_is_the_libclang_sibling_dir(clang):
  prefix = clang.toolchain_prefix()
  # libc++ headers ship as siblings of libclang.so under clang/native.
  assert prefix.endswith("clang/native")


def test_parse_package_attributes_symbols_to_defining_files(clang, tmp_path):
  _write(tmp_path, "alpha.h", "int alpha_fn() { return 1; }\n")
  _write(tmp_path, "beta.h", '#include "alpha.h"\nint beta_fn() { return 2; }\n')
  outcome = clang.parse_package(str(tmp_path))
  by_file = {s.relative_path: s.qualified_name for s in outcome.symbols}
  # beta.h pulls in alpha.h, but each function is attributed to the
  # file that *defines* it.
  assert by_file == {"alpha.h": "alpha_fn", "beta.h": "beta_fn"}
  assert outcome.backend == "clang-session"
  assert outcome.tus_parsed <= 2


def test_resolve_events_carry_resolution_outcomes(clang, tmp_path):
  _write(tmp_path, "local.h", "#include <vector>\n")
  _write(tmp_path, "root.cpp", '#include "local.h"\n'
         '#include "nope_missing_zzz.h"\n')
  outcome = clang.parse_package(str(tmp_path))
  resolved_outside = [
      e for e in outcome.resolve_events
      if e.resolved_path and not e.resolved_path.startswith(str(tmp_path))
  ]
  unresolved = [e for e in outcome.resolve_events if not e.resolved_path]
  # <vector> resolves to a real toolchain header outside the package
  # (the wheel's bundled libc++ prefix on a bare toolchain, GCC's
  # libstdc++ headers where clang auto-detects them).
  assert any(os.path.isfile(e.resolved_path) for e in resolved_outside)
  # The missing include surfaces as an unresolved event keyed by its
  # written spelling: bare when backed by clang's diagnostic, quoted
  # when reconstructed from the directive scan (which path fires is
  # environment-dependent; both are valid session output).
  assert any(
      e.spelling and e.spelling.strip('"') == "nope_missing_zzz.h" for e in unresolved)


def test_parse_package_batches_share_one_wrapper_per_uncovered_chunk(clang, tmp_path):
  for i in range(6):
    _write(tmp_path, f"m{i}.h", f"int m{i}_fn() {{ return {i}; }}\n")
  outcome = clang.parse_package(str(tmp_path))
  # Six isolated headers with no includes between them: the covering
  # loop must batch them, not parse six separate wrapper TUs.
  assert outcome.tus_parsed == 1
  assert {s.relative_path for s in outcome.symbols} == {f"m{i}.h" for i in range(6)}


def test_parse_package_dedupes_symbols_seen_through_batches(clang, tmp_path):
  _write(tmp_path, "shared.h", "int shared_fn() { return 3; }\n")
  for i in range(40):
    _write(tmp_path, f"inc{i}.h", '#include "shared.h"\n')
  outcome = clang.parse_package(str(tmp_path))
  shared = [s for s in outcome.symbols if s.qualified_name == "shared_fn"]
  assert len(shared) == 1
  assert shared[0].relative_path == "shared.h"


def test_parse_package_cache_dir_survives_a_reload_and_leaves_no_tmp_files(
    clang, tmp_path):
  # The cache lives OUTSIDE the package root: persisted wrappers are
  # C++ files and would otherwise enter the next plan scan (the
  # pipeline colocates the cache with the index store, never in-tree).
  _write(tmp_path, "alpha.h", "int alpha_fn() { return 1; }\n")
  _write(tmp_path, "beta.h", '#include "alpha.h"\nint beta_fn() { return 2; }\n')
  cache_dir = tmp_path.parent / f"{tmp_path.name}-astcache"
  first = clang.parse_package(str(tmp_path), cache_dir=str(cache_dir))
  # Second parse over the same tree + cache dir reloads instead of
  # reparsing (tus_parsed == 0 on the reload path).
  second = clang.parse_package(str(tmp_path), cache_dir=str(cache_dir))
  assert second.tus_parsed == 0
  assert {s.qualified_name for s in second.symbols
         } == {s.qualified_name for s in first.symbols}
  assert [e.spelling for e in second.resolve_events
         ] == [e.spelling for e in first.resolve_events]
  # Atomic-write discipline: no stray tmp dotfiles survive anywhere.
  leftover_names = []
  for _, dirnames, filenames in os.walk(cache_dir):
    leftover_names.extend(name for name in dirnames + filenames
                          if name.startswith(".batch-") or
                          name.startswith(".events-") or name.startswith(".wrapper-"))
  assert leftover_names == []
  # The cache layout is one subdirectory per plan key; artifacts are
  # the events marker, the definition-preference keys side file
  # (replayed, never re-derived on reload), the per-batch ASTs, and
  # the persisted wrappers.
  plan_keys = os.listdir(cache_dir)
  assert len(plan_keys) == 1
  artifact_names = set(os.listdir(os.path.join(cache_dir, plan_keys[0])))
  batches = {
      name for name in artifact_names
      if name.startswith("batch-") and name.endswith(".ast")
  }
  wrappers = {
      name for name in artifact_names if name.startswith("__ai_librarian_session_")
  }
  assert artifact_names == {"events", "def_keys"} | batches | wrappers
  assert len(batches) == first.tus_parsed
  assert os.path.exists(os.path.join(cache_dir, plan_keys[0], "events"))
  assert os.path.exists(
      os.path.join(cache_dir, plan_keys[0], f"batch-{first.tus_parsed}.ast"))


def test_parse_package_rejects_missing_root(clang, tmp_path):
  with pytest.raises(ClangUnavailable, match="vanished"):
    clang.parse_package(str(tmp_path / "missing"))


def test_parse_package_rejects_root_without_headers(clang, tmp_path):
  (tmp_path / "notes").mkdir()
  (tmp_path / "readme.md").write_text("not C++\n")
  with pytest.raises(ClangUnavailable, match="no C\\+\\+ files"):
    clang.parse_package(str(tmp_path))


def test_umbrella_candidates_ranks_max_fanout_first(tmp_path):
  # abseil-style layout: an umbrella that includes many siblings must
  # lead the covering plan — no ecosystem name is hard-coded anywhere.
  for i in range(4):
    _write(tmp_path, f"absl/inner{i}.h", f"int inner{i}_fn() {{ return {i}; }}\n")
  _write(
      tmp_path, "absl/absl.h", "#include \"inner0.h\"\n"
      "#include \"inner1.h\"\n"
      "#include \"inner2.h\"\n"
      "#include \"inner3.h\"\n")
  _write(tmp_path, "stray.h", "int stray_fn() { return 9; }\n")
  plan = umbrella_candidates(str(tmp_path), ["absl/absl.h", "stray.h"] +
                             [f"absl/inner{i}.h" for i in range(4)])
  assert plan[0] == "absl/absl.h"


def test_umbrella_candidates_namesake_when_graph_silent(tmp_path):
  # Include graph silent (no file references package siblings): the
  # package-namesake root header (stem == the package directory name)
  # leads the covering plan.
  _write(tmp_path / "pybind11", "pybind11.h", "int pybind11_fn() { return 1; }\n")
  _write(tmp_path / "pybind11", "lonely.h", "#include <vector>\n")
  plan = umbrella_candidates(str(tmp_path / "pybind11"), ["pybind11.h", "lonely.h"])
  assert plan[0] == "pybind11.h"


def test_umbrella_candidates_includers_outrank_popular_target(tmp_path):
  # Two includers of the namesake: each includer's closure already
  # covers the namesake, so the includers lead (their union after two
  # parses covers all three files); the namesake itself trails.
  _write(tmp_path, "pybind11.h", "int pybind11_fn() { return 1; }\n")
  _write(tmp_path, "detail/easy.h", '#include "pybind11.h"\n')
  _write(tmp_path, "detail/init.h", '#include "pybind11.h"\n')
  plan = umbrella_candidates(str(tmp_path),
                             ["pybind11.h", "detail/easy.h", "detail/init.h"])
  assert set(plan[:2]) == {"detail/easy.h", "detail/init.h"}
  assert plan[2] == "pybind11.h"


def test_umbrella_candidates_read_graph_from_disk_without_texts(tmp_path):
  # No texts_by_rel: the graph falls back to reading the files itself
  # (the pipeline's session call path), and quoted spellings that name
  # non-package targets inflate no file's fanout.
  _write(tmp_path, "core.h", '#include "detail/format.h"\n')
  _write(tmp_path, "detail/format.h", "#include <vector>\n")
  plan = umbrella_candidates(str(tmp_path), ["core.h", "detail/format.h"])
  assert plan[0] == "core.h"
  assert plan[1] == "detail/format.h"


def test_umbrella_candidates_system_includes_do_not_inflate_fanout(tmp_path):
  # A file that only includes system/unknown spellings has zero
  # package fanout and must not outrank the true umbrella.
  _write(tmp_path, "os_layer.h", "#include <sys/types.h>\n"
         "#include \"missing_sibling.h\"\n")
  _write(tmp_path, "api.h", '#include "inner.h"\n')
  _write(tmp_path, "inner.h", "int inner_fn() { return 1; }\n")
  plan = umbrella_candidates(str(tmp_path), ["os_layer.h", "api.h", "inner.h"])
  assert plan[0] == "api.h"


def test_umbrella_candidates_include_graph_dedupes_repeats(tmp_path):
  # Repeated includes of the same header inflate nothing: distinct
  # targets decide the fanout.
  _write(tmp_path, "repeater.h", '#include "shared.h"\n'
         '#include "shared.h"\n'
         '#include "shared.h"\n')
  _write(tmp_path, "shared.h", "int shared_fn() { return 1; }\n")
  plan = umbrella_candidates(str(tmp_path), ["repeater.h", "shared.h"])
  assert plan == ["repeater.h", "shared.h"]


def test_parse_package_skips_function_locals_but_keeps_globals(clang, tmp_path):
  # Function locals have no cross-file identity and repeat per parse
  # context; the session walk must not index them, while namespace
  # globals and class statics (real linkage) survive.
  _write(
      tmp_path, "locals.h", "#pragma once\n"
      "inline int namespace_global = 1;\n"
      "struct Holder {\n"
      "  static inline int class_static = 2;\n"
      "  inline int method() { int method_local = 3; return method_local; }\n"
      "};\n"
      "inline int plain_fn() { int plain_local = 4; return plain_local; }\n"
      "inline int lambda_host() {\n"
      "  auto fn = [] { int lambda_local = 5; return lambda_local; };\n"
      "  return fn();\n"
      "}\n")
  outcome = clang.parse_package(str(tmp_path))
  names = {s.qualified_name for s in outcome.symbols}
  assert "plain_local" not in names
  assert "Holder::method_local" not in names
  assert "lambda_local" not in names
  assert "namespace_global" in names
  assert "Holder::class_static" in names
  assert "Holder::method" in names
  assert "plain_fn" in names


def test_parse_package_flag_groups_cover_whole_package(clang, tmp_path):
  # Two flag groups over three unrelated headers: every file is still
  # covered, and a symbol behind a DB-provided define surfaces (the
  # heuristic flags alone would hide it).
  _write(tmp_path, "defined.h", "#ifdef WITH_DB_FLAG\n"
         "int defined_fn() { return 1; }\n#endif\n")
  _write(tmp_path, "other.h", "int other_fn() { return 2; }\n")
  outcome = clang.parse_package(
      str(tmp_path),
      flag_groups=((("-DWITH_DB_FLAG=1",), ("defined.h",)), (("",), ())),
  )
  names = {s.qualified_name for s in outcome.symbols}
  assert "defined_fn" in names
  assert "other_fn" in names


def test_parse_package_reparses_cross_partition_includer(clang, tmp_path):
  # A fallback-flag TU that #includes a DB-group TU preprocesses the
  # latter with the wrong flags (here: no include path, so the macro
  # generating the definition stays unexpanded). Symbol coverage is
  # partition-local, so the owning partition still parses the file
  # itself and the expanded name surfaces alongside the fallback one.
  include_root = _env_only_include_root(tmp_path)
  _write(
      tmp_path, "python/module.cc", "#include <envonly/envonly.h>\n"
      "#define MAKE_FN(name) int name() { return 1; }\n"
      "MAKE_FN(generated_entry);\n")
  _write(tmp_path, "consumer.cc",
         '#include "python/module.cc"\nint consumer_fn() { return 2; }\n')
  outcome = clang.parse_package(
      str(tmp_path),
      files=["consumer.cc", "python/module.cc"],
      flag_groups=(
          ((f"-isystem{include_root}",), ("python/module.cc",)),
          ((), ()),
      ),
  )
  names = {s.qualified_name for s in outcome.symbols}
  assert "generated_entry" in names
  assert "consumer_fn" in names


def test_parse_package_flag_groups_none_matches_heuristic(clang, tmp_path):
  _write(tmp_path, "alpha.h", "int alpha_fn() { return 1; }\n")
  _write(tmp_path, "beta.h", '#include "alpha.h"\nint beta_fn() { return 2; }\n')
  plain = clang.parse_package(str(tmp_path))
  heuristic = clang.parse_package(str(tmp_path), flag_groups=None)
  assert {s.qualified_name for s in plain.symbols
         } == {s.qualified_name for s in heuristic.symbols}
  assert heuristic.tus_parsed == plain.tus_parsed


def test_parse_package_flag_groups_reparse_on_flag_change(clang, tmp_path):
  # The AST cache key mixes the flag groups: the same tree under a
  # different DB must re-parse (cold), then stay warm unchanged.
  _write(tmp_path, "alpha.h", "int alpha_fn() { return 1; }\n")
  cache_dir = tmp_path.parent / f"{tmp_path.name}-astcache"
  first = clang.parse_package(str(tmp_path),
                              cache_dir=str(cache_dir),
                              flag_groups=((("-DFIRST=1",), ()),))
  assert first.tus_parsed >= 1
  same = clang.parse_package(str(tmp_path),
                             cache_dir=str(cache_dir),
                             flag_groups=((("-DFIRST=1",), ()),))
  assert same.tus_parsed == 0  # warm: unchanged flags replay ASTs
  changed = clang.parse_package(str(tmp_path),
                                cache_dir=str(cache_dir),
                                flag_groups=((("-DSECOND=1",), ()),))
  assert changed.tus_parsed >= 1  # flag change -> cold re-parse


def test_parse_package_flags_schema_partitions_the_cache(clang, tmp_path):
  # The schema tag is a cache key component of its own: identical flags
  # under "cdb-v1" parse cold into their own partition and leave the
  # untagged entry untouched (no global invalidation), and a warm
  # reload within the same schema replays instead of reparsing.
  _write(tmp_path, "alpha.h", "int alpha_fn() { return 1; }\n")
  cache_dir = tmp_path.parent / f"{tmp_path.name}-astcache"
  groups = ((("-DFROM_DB=1",), ()),)
  untagged = clang.parse_package(str(tmp_path),
                                 cache_dir=str(cache_dir),
                                 flag_groups=groups)
  assert untagged.tus_parsed >= 1
  untagged_keys = set(os.listdir(cache_dir))
  assert len(untagged_keys) == 1
  tagged = clang.parse_package(str(tmp_path),
                               cache_dir=str(cache_dir),
                               flag_groups=groups,
                               flags_schema="cdb-v1")
  assert tagged.tus_parsed >= 1  # cold: new partition, no stale replay
  tagged_keys = set(os.listdir(cache_dir))
  assert len(tagged_keys) == 2
  assert untagged_keys <= tagged_keys  # heuristic entry still intact
  warm = clang.parse_package(str(tmp_path),
                             cache_dir=str(cache_dir),
                             flag_groups=groups,
                             flags_schema="cdb-v1")
  assert warm.tus_parsed == 0
  assert {s.qualified_name for s in warm.symbols
         } == {s.qualified_name for s in tagged.symbols}
  assert [e.spelling for e in warm.resolve_events
         ] == [e.spelling for e in tagged.resolve_events]


def _write_env_only_consumer(pkg):
  (pkg / "consumer.h").write_text(
      '#include <envonly/envonly.h>\n\ninline int envonly_anchor() {\n  return 1;\n}\n')


def _env_only_include_root(tmp_path):
  """``env/src`` — the dir under which ``<envonly/envonly.h>`` resolves."""
  root = tmp_path / "env" / "src"
  (root / "envonly").mkdir(parents=True)
  (root / "envonly" / "envonly.h"
  ).write_text("#pragma once\n\ninline int envonly_value() {\n  return 42;\n}\n")
  return root


def test_parse_package_env_include_dirs_resolve_missing_header(clang, tmp_path):
  # Part B layer B.4.2: identical package text — unresolved before,
  # resolved once the env header dir is fed in.
  pkg = tmp_path / "pkg"
  pkg.mkdir()
  _write_env_only_consumer(pkg)
  env_include = _env_only_include_root(tmp_path)

  plain = clang.parse_package(str(pkg))
  assert any(e.spelling == "<envonly/envonly.h>" and e.resolved_path is None
             for e in plain.resolve_events)

  with_env = clang.parse_package(str(pkg), include_dirs=(str(env_include),))
  assert any(e.spelling == "<envonly/envonly.h>" and e.resolved_path
             for e in with_env.resolve_events)


def test_parse_package_env_include_dirs_partition_the_cache(clang, tmp_path):
  # The session itself keys the cache on flags_schema alone; the
  # partition guarantee comes from ParseStage folding the env dir set
  # into the schema tag (Part B layer B.4.2): same schema replays
  # warm, an env-tagged schema parses cold into its own partition.
  pkg = tmp_path / "pkg"
  pkg.mkdir()
  _write_env_only_consumer(pkg)
  env_include = _env_only_include_root(tmp_path)
  cache_dir = tmp_path / "astcache"

  cold = clang.parse_package(str(pkg), cache_dir=str(cache_dir))
  assert cold.tus_parsed >= 1

  replay = clang.parse_package(str(pkg),
                               cache_dir=str(cache_dir),
                               include_dirs=(str(env_include),))
  assert replay.tus_parsed == 0  # same schema -> warm replay

  env_cold = clang.parse_package(str(pkg),
                                 cache_dir=str(cache_dir),
                                 flags_schema="heuristic+env-deadbeef",
                                 include_dirs=(str(env_include),))
  assert env_cold.tus_parsed >= 1  # env schema -> cold re-parse
  assert any(e.spelling == "<envonly/envonly.h>" and e.resolved_path
             for e in env_cold.resolve_events)

  warm = clang.parse_package(str(pkg),
                             cache_dir=str(cache_dir),
                             flags_schema="heuristic+env-deadbeef",
                             include_dirs=(str(env_include),))
  assert warm.tus_parsed == 0
  assert [e.spelling for e in warm.resolve_events
         ] == [e.spelling for e in env_cold.resolve_events]
