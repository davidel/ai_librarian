"""``go.mod`` manifest reading for the Go adapter.

Go packages are described by `go.mod` (the Modules manifest). It is a
small line-oriented format — `module`, `go`, `require` (single-line and
block forms), `replace`, `exclude`, `retract` — parsed here with the
stdlib only, no toolchain and no third-party TOML-style dependency.

Only two facts matter to the index:

  * the module path (``module github.com/org/repo``), which keys the
    lane (``go:<last element>``) and is the prefix intra-module
    ``import`` spellings resolve against;
  * the required module paths (from `require` blocks and single-line
    ``require x v1.2.3`` entries), which feed ``declared_dependencies``.

`replace` directives rewrite dependency *sources* but not the
``import`` spellings downstream packages write, so they are ignored —
the same policy as ignoring renamed Rust deps: the written import form
is the resolution currency. `exclude`/`retract` are version-selection
facts, irrelevant to name resolution. Malformed input yields empty
results (never raises): a package with a broken `go.mod` must still be
parseable, matching the Cargo reader's tolerance.
"""

import os

__all__ = ["GO_MOD", "go_dependency_names", "go_module_path"]

GO_MOD = "go.mod"


def go_module_path(package_root):
  """The module path declared in ``package_root/go.mod``, or ``None``.

  Args:
    package_root: Absolute filesystem path of the indexed package.

  Returns:
    str | None: The ``module`` directive's path (verbatim,
    case-sensitive — Go import paths are), or ``None`` when absent or
    unreadable.
  """
  for line in _lines(package_root):
    stripped = _strip_comment(line).strip()
    if stripped.startswith("module"):
      value = stripped[len("module"):].strip()
      if value:
        return value.split()[0]
      return None
  return None


def go_dependency_names(package_root):
  """Required module paths from ``package_root/go.mod``.

  Both ``require path v1.2.3`` single lines and multi-line ``require (
  ... )`` blocks contribute; each entry keeps the full module path (the
  spelling Go ``import`` statements write). Version suffixes are
  dropped. Local ``replace`` targets are NOT merged in: they are
  alternative sources for the same import paths, not additional ones.
  """
  deps = set()
  in_block = False
  for line in _lines(package_root):
    stripped = _strip_comment(line).strip()
    if not stripped:
      continue
    if in_block:
      if stripped == ")":
        in_block = False
        continue
      name = _require_name(stripped)
      if name:
        deps.add(name)
      continue
    if stripped.startswith("require"):
      body = stripped[len("require"):].strip()
      if body.startswith("("):
        in_block = True
        continue
      name = _require_name(body)
      if name:
        deps.add(name)
  return frozenset(deps)


def _require_name(entry):
  """Module path from one ``path vX.Y.Z`` require entry."""
  parts = entry.split()
  if len(parts) >= 2 and parts[0] and not parts[0].startswith("("):
    return parts[0]
  return None


def _strip_comment(line):
  """Drop a trailing ``//`` comment (go.mod has no block comments)."""
  index = line.find("//")
  return line if index < 0 else line[:index]


def _lines(package_root):
  """go.mod lines, or an empty iterator on any read failure."""
  path = os.path.join(package_root, GO_MOD)
  try:
    with open(path, encoding="utf-8") as handle:
      return handle.readlines()
  except OSError:
    return []
