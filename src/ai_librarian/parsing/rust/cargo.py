"""Cargo.toml manifest reading for the Rust adapter.

Rust packages are described by `Cargo.toml` (TOML). Python 3.11+'s
stdlib `tomllib` parses it — no third-party TOML dependency is added.
Only two facts matter to the index:

  * the package's crate name (``[package] name``), which keys the
    lane (``rust:<name>``) and identifies the crate in `crate::` paths;
  * the dependency names (keys across ``[dependencies]``,
    ``[dev-dependencies]``, ``[build-dependencies]`` and their
    ``target.<...>`` nested tables), which classify bare use roots as
    external crates (design D4).

Workspace members are *not* followed here: each member Cargo.toml is
discovered as its own package by the BFS auto-indexer (design D2).
"""

import os
import tomllib

#: Manifest file name claimed by this language's packages.
CARGO_TOML = "Cargo.toml"

#: Cargo dependency sections whose *keys* are extern-crate names.
_DEPENDENCY_SECTIONS = ("dependencies", "dev-dependencies", "build-dependencies")


def cargo_package_name(package_root):
  """The crate name declared by the package's Cargo.toml, or ``None``.

  A Cargo.toml without a ``[package] name`` (or an unreadable one)
  yields ``None`` — callers fall back to the directory name, matching
  how the JS adapter treats a package.json without a name.
  """
  data = _read(package_root)
  if not data:
    return None
  package = data.get("package")
  if not isinstance(package, dict):
    return None
  name = package.get("name")
  return name if isinstance(name, str) and name else None


def cargo_dependency_names(package_root):
  """Sorted set of extern-crate names declared by the manifest.

  Collects plain keys of every dependency section plus the same
  sections nested under ``target.<triple-or-cfg>.`` tables. Renamed
  dependencies (``foo = { package = "bar" }``) are indexed under the
  *local* name (``foo``) because that is the spelling used in
  ``use foo::...`` paths — the rename's real crate is resolved
  upstream by Cargo, not by the index.
  """
  data = _read(package_root)
  if not data:
    return frozenset()
  names = set()
  for section, value in data.items():
    if not isinstance(value, dict):
      continue
    if section in _DEPENDENCY_SECTIONS:
      names.update(k for k in value if isinstance(k, str))
    elif section == "target":
      for target_value in value.values():
        if not isinstance(target_value, dict):
          continue
        for dep_section in _DEPENDENCY_SECTIONS:
          nested = target_value.get(dep_section)
          if isinstance(nested, dict):
            names.update(k for k in nested if isinstance(k, str))
  return frozenset(names)


def _read(package_root):
  """Parsed Cargo.toml for ``package_root``, or ``{}`` on any failure."""
  path = os.path.join(package_root, CARGO_TOML)
  try:
    with open(path, "rb") as handle:
      return tomllib.load(handle)
  except (OSError, tomllib.TOMLDecodeError):
    return {}
