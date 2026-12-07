"""Module-size ratchet: keep files from silently regrowing.

Every source file must stay at or under 800 lines, except the six
legacy giants tabled here at their size at the time of the config
split. The table only shrinks: when a giant is split, its entry is
deleted (and never re-added); new files must fit the uniform cap from
day one. This is the fitness function for the module-size refactor.
"""

from pathlib import Path

#: Uniform cap for all src files without a table entry.
CAP = 800

#: Legacy giants, tabled at their size at the config-split commit.
#: Each entry is removed once its file is split (never re-added).
TABLED = {
    "indexer/pipeline.py": 2119,
    "parsing/cpp_adapter.py": 1055,
    "parsing/clang_session.py": 1006,
    "models.py": 855,
    "indexer/source_loader.py": 784,
    "parsing/compile_db.py": 757,
}

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "ai_librarian"


def test_module_size_ratchet():
  violations = []
  for path in sorted(SRC_ROOT.rglob("*.py")):
    rel = str(path.relative_to(SRC_ROOT))
    lines = len(path.read_text(encoding="utf-8").splitlines())
    limit = TABLED.get(rel, CAP)
    if lines > limit:
      violations.append(f"{rel}: {lines} > {limit}")
  assert not violations, "module-size ratchet exceeded:\n" + "\n".join(violations)
