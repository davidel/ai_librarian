"""Tests for the single-session clang extraction engine (R3 Phase A).

These exercise the public ``parse_package`` contract only — no poking
at module internals. Fixtures are real C++ packages on tmp paths; the
bundled libclang is a sanctioned test dependency (see
``test_cpp_clang_ng_backend.py``).
"""

import pytest

from ai_librarian.parsing import clang_session
from ai_librarian.parsing.clang_ng_backend import ClangUnavailable


def _write(tmp_path, rel, content):
  target = tmp_path / rel
  target.parent.mkdir(parents=True, exist_ok=True)
  target.write_text(content)
  return rel


@pytest.fixture(scope="module")
def _session_available():
  try:
    clang_session.toolchain_prefix()
  except ClangUnavailable as exc:
    pytest.skip(f"libclang unavailable: {exc}")


def test_toolchain_prefix_is_the_libclang_sibling_dir(_session_available):
  prefix = clang_session.toolchain_prefix()
  # libc++ headers ship as siblings of libclang.so under clang/native.
  assert prefix.endswith("clang/native")


def test_parse_package_attributes_symbols_to_defining_files(_session_available,
                                                            tmp_path):
  _write(tmp_path, "alpha.h", "int alpha_fn() { return 1; }\n")
  _write(tmp_path, "beta.h", '#include "alpha.h"\nint beta_fn() { return 2; }\n')
  outcome = clang_session.parse_package(str(tmp_path))
  by_file = {s.relative_path: s.qualified_name for s in outcome.symbols}
  # beta.h pulls in alpha.h, but each function is attributed to the
  # file that *defines* it.
  assert by_file == {"alpha.h": "alpha_fn", "beta.h": "beta_fn"}
  assert outcome.backend == "clang-session"
  assert outcome.tus_parsed <= 2


def test_resolve_events_carry_resolution_outcomes(_session_available, tmp_path):
  _write(tmp_path, "local.h", "#include <vector>\n")
  _write(tmp_path, "root.cpp", '#include "local.h"\n'
         '#include "nope_missing_zzz.h"\n')
  outcome = clang_session.parse_package(str(tmp_path))
  prefix = clang_session.toolchain_prefix()
  resolved_outside = [
      e for e in outcome.resolve_events
      if e.resolved_path and not e.resolved_path.startswith(str(tmp_path))
  ]
  unresolved = [e for e in outcome.resolve_events if not e.resolved_path]
  # <vector> resolves under the clang prefix (toolchain evidence).
  assert any(e.resolved_path.startswith(prefix) for e in resolved_outside)
  # The missing include surfaces as an unresolved spelling event.
  assert any(e.spelling == "nope_missing_zzz.h" for e in unresolved)


def test_parse_package_batches_share_one_wrapper_per_uncovered_chunk(
    _session_available, tmp_path):
  for i in range(6):
    _write(tmp_path, f"m{i}.h", f"int m{i}_fn() {{ return {i}; }}\n")
  outcome = clang_session.parse_package(str(tmp_path))
  # Six isolated headers with no includes between them: the covering
  # loop must batch them, not parse six separate wrapper TUs.
  assert outcome.tus_parsed == 1
  assert {s.relative_path for s in outcome.symbols} == {f"m{i}.h" for i in range(6)}


def test_parse_package_dedupes_symbols_seen_through_batches(_session_available,
                                                            tmp_path):
  _write(tmp_path, "shared.h", "int shared_fn() { return 3; }\n")
  for i in range(40):
    _write(tmp_path, f"inc{i}.h", '#include "shared.h"\n')
  outcome = clang_session.parse_package(str(tmp_path))
  shared = [s for s in outcome.symbols if s.qualified_name == "shared_fn"]
  assert len(shared) == 1
  assert shared[0].relative_path == "shared.h"


def test_parse_package_rejects_missing_root(_session_available, tmp_path):
  with pytest.raises(ClangUnavailable, match="vanished"):
    clang_session.parse_package(str(tmp_path / "missing"))


def test_parse_package_rejects_root_without_headers(_session_available, tmp_path):
  (tmp_path / "notes").mkdir()
  (tmp_path / "readme.md").write_text("not C++\n")
  with pytest.raises(ClangUnavailable, match="no C\\+\\+ files"):
    clang_session.parse_package(str(tmp_path))
