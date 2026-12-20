"""Intra-crate module-path helpers for the Rust adapter.

Rust name resolution lives on a *module tree*, not a file tree: a
crate root (``src/lib.rs`` / ``src/main.rs``) declares child modules
either as inline ``mod m { .. }`` blocks or as files (``mod m;`` →
``m.rs`` or ``m/mod.rs``). The module path of an item — e.g.
``crate::util::colors::Color`` — is what ``use`` paths are matched
against, so the adapter mints one per file (design D7):

  * ``src/lib.rs``      → ``crate``
  * ``src/util.rs``     → ``crate::util``
  * ``src/util/mod.rs`` → ``crate::util``  (2015-style, same module)
  * inline ``mod m { .. }`` children extend the parent path with ``m``

Pure path/string reasoning; no tree-sitter import here.
"""

import os

#: Crate-root file *stems*, in Cargo/rustc preference order.
CRATE_ROOTS = ("lib", "main")

#: Conventional source directory inside a package.
SRC_DIR = "src"


def module_path_of(rel_path):
  """The intra-crate module path of one file, e.g. ``crate::util``.

  ``rel_path`` is package-root relative with POSIX separators. Files
  outside ``src/`` (tests, examples, benches) resolve to their own
  file-stem module — they are separate crates to rustc, but indexing
  them under the file-derived path keeps their symbols addressable
  without inventing crate-target lanes (design D2).
  """
  normalized = rel_path.replace(os.sep, "/").lstrip("/")
  parts = normalized.split("/")
  parts[-1] = os.path.splitext(parts[-1])[0]
  if parts[-1] == "mod" and len(parts) > 1:
    parts = parts[:-1]
  if len(parts) >= 2 and parts[0] == SRC_DIR and parts[1] in CRATE_ROOTS:
    return "crate"
  if parts and parts[0] == SRC_DIR:
    parts = parts[1:]
  if len(parts) == 1 and parts[0] in CRATE_ROOTS:
    # A stray crate-root file outside src/ still names the crate.
    return "crate"
  return "::".join(["crate", *parts]) if parts else "crate"


def is_crate_root(rel_path):
  """Whether ``rel_path`` is the crate root of its package."""
  normalized = rel_path.replace(os.sep, "/").lstrip("/")
  parts = normalized.split("/")
  return (len(parts) == 2 and parts[0] == SRC_DIR and parts[1] in CRATE_ROOTS)


def mod_file_candidates(parent_path, mod_name):
  """File candidates a ``mod <name>;`` declaration may bind to.

  ``parent_path`` is the declaring file's module path prefix (the
  *file* directory, package-relative, without extension). Returns the
  2018-style ``<dir>/<name>.rs`` first, then the 2015-style
  ``<dir>/<name>/mod.rs`` — rustc's own preference order.
  """
  directory = os.path.dirname(parent_path.replace(os.sep, "/"))
  directory = directory.lstrip("/")
  plain = f"{directory}/{mod_name}.rs" if directory else f"{mod_name}.rs"
  nested = (f"{directory}/{mod_name}/mod.rs" if directory else f"{mod_name}/mod.rs")
  return (plain, nested)


def relative_module_path(module_path, levels_up, from_module):
  """Resolve ``super::``-style navigation in the module tree.

  Returns the module path ``levels_up`` parents above ``from_module``,
  with ``module_path`` (the remainder after the ``super::`` run,
  ``""`` for a bare ``super``) appended. ``None`` when the walk climbs
  above ``crate`` — such paths are invalid Rust and resolve to nothing.
  """
  segments = from_module.split("::") if from_module else []
  for _ in range(levels_up):
    if not segments or segments[-1] == "crate":
      return None
    segments.pop()
  if not segments:
    segments = ["crate"]
  suffix = [s for s in module_path.split("::") if s] if module_path else []
  return "::".join(segments + suffix)
