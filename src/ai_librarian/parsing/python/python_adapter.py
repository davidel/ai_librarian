"""Language adapter for Python sources.

Extracts module-level functions and classes plus their methods, records
imports (``import x.y`` / ``from x import y as z`` — aliases normalized
away so import strings can be matched against the Python profile's
known-module allowlist),
and classifies every call site:

* ``plain`` — bare name call (``helper()``): resolution is deferred to the
  Phase 3 import-resolution gate.
* ``self`` — ``self.method()``: statically resolvable to the enclosing
  class *when* the method is defined in the same class body.
* ``attr`` — ``obj.method()``: receiver is a bare name; resolution deferred.
* ``super`` — ``super().method()``: resolved via the enclosing class's
  MRO (approximated statically).
* ``builtin`` — ``print()``, ``len()``: classified as KNOWN (stdlib).

Data flow per Python file:

  source text -> AST walk (tree-sitter or fallback) ->
    ExtractedSymbol per definition (function, class, method) +
    ModuleImports{python: ["os", "from x import y"]} +
    ModuleHeader (module docstring + top comments)

Aliases are normalized away: ``import pandas as pd`` becomes just
"pandas" so the import string can be matched against the Python
profile's known-module allowlist without alias variance.

Why ``lane_key`` is the bare root: Python verdict keys and websearch
lanes carry no prefix — ``numpy`` matches the ecosystem entry
directly, no ``py:`` or ``python:`` namespace needed.

``module_prefix`` is the dotted module path of a file (``pkg.mod`` for
``pkg/mod.py``); the call graph's module-scope candidate enumeration
reuses this so resolution and naming agree across the gate and the
usage-surface stage.
  class *when* the method is defined there; otherwise a `DynamicCall`
  (override dispatch through a subclass is intentional dynamism).
* ``class`` — ``Klass.method()`` on a locally defined class: resolvable.
* ``attribute`` — ``obj.method()`` with a non-self receiver: recorded as
  evidence with no resolved target.

Design choice: ``@property``/``@staticmethod``/``@classmethod`` are
recorded in ``keywords`` rather than changing ``kind`` — the summarizer
needs the decorator text, and Phase 3 needs kind == ``method`` to build
the class→method containment edges.
"""

import ast
import keyword
import os
import re
import sys

from ai_librarian.models import (
    CallEdge,
    DynamicCall,
    ExtractedSymbol,
    ModuleImports,
)
from ai_librarian.parsing.base import (
    LanguageAdapter,
    ModuleHeader,
    ParseError,
    ParseResult,
    _node_text,
)
from ai_librarian.parsing.comments import normalize_python_comment, preceding_block

__all__ = ["PythonAdapter"]

#: Top-level directory names that never contribute import roots: they
#: hold tests, docs, or runnable scripts rather than importable code.
#: Matched by name at the import-root level only. Part of the
#: detection ladder in :meth:`PythonAdapter.detect_import_roots`.
_NON_IMPORT_ROOT_DIRS = frozenset([
    "tests",
    "test",
    "examples",
    "example",
    "scripts",
    "script",
    "docs",
    "doc",
    "tools",
    "tool",
    "benchmarks",
    "bench",
])


def _is_valid_import_root(name):
  """Whether ``name`` can be the first segment of an import."""
  return bool(name) and name.isidentifier() and not keyword.iskeyword(name)


def _src_layout_roots(candidates):
  """Roots from the ``src/`` layout: strip ``src/``, then anchor.

  ``src`` is a container directory for importable code, never
  itself importable, so the ladder simply re-anchors the stripped
  paths — ``src/pkg/__init__.py`` anchors ``pkg`` exactly as a
  flat ``pkg/__init__.py`` would.
  """
  stripped = [path[len("src/"):] for path in candidates if path.startswith("src/")]
  if not stripped:
    return ()
  return _anchor_roots(stripped)


def _anchor_roots(candidates):
  """Top-level importable segments of the given relative paths.

  A bare ``<name>.py`` at the root is itself importable; any file
  under a top-level directory contributes that directory's name
  when it is a valid import root (namespace packages without an
  ``__init__.py`` anchor the same way). Non-import directories
  (tests, docs, …) never contribute.
  """
  roots = set()
  for path in candidates:
    top = path.split("/", 1)[0]
    if top in _NON_IMPORT_ROOT_DIRS:
      continue
    if "/" not in path:
      # A bare `<name>.py` at the import root is itself importable;
      # `<name>.py` elsewhere in the tree is a script, not a root.
      candidate = path[:-3] if path.endswith(".py") else path
      if _is_valid_import_root(candidate):
        roots.add(candidate)
      continue
    if _is_valid_import_root(top):
      roots.add(top)
  return tuple(sorted(roots))


def _resolve_module(relative_path, roots):
  """Dotted module for a ``.py`` path under the best-matching root.

  The single resolver shared by naming (``module_prefix`` /
  ``local_module_names``) and resolution (``interpretation``), so
  the three can never drift apart. Segment-wise matching anywhere
  in the path (``pkg`` does not match ``pkgx/mod.py``); the longest
  matching root wins, ties broken by shallowest position — so
  ``src/pkg/mod.py`` under root ``pkg`` resolves to ``pkg.mod``
  however the tree above ``pkg/`` is laid out, and a bare
  ``__init__.py`` at the root names the (first) root itself.
  Returns ``None`` when the path sits under no declared root.
  """
  if not relative_path:
    return None
  stripped = relative_path[:-3] if relative_path.endswith(".py") else relative_path
  parts = [part for part in stripped.split("/") if part]
  if parts and parts[-1] == "__init__":
    parts = parts[:-1]
  if not parts:
    return roots[0] if roots else None
  best_start = None
  best_len = 0
  for root in roots or ():
    root_parts = root.split(".")
    if not root_parts or len(root_parts) > len(parts):
      continue
    for start in range(0, len(parts) - len(root_parts) + 1):
      if parts[start:start + len(root_parts)] == root_parts:
        # Longest match wins; equal-length ties break to the
        # shallowest position in the path (`sql/schema.py` under
        # roots {schema, sql} is `sql.schema`, whichever root the
        # detection order lists first).
        if (len(root_parts) > best_len or (len(root_parts) == best_len and
                                           (best_start is None or start < best_start))):
          best_start = start
          best_len = len(root_parts)
        break
  if best_start is None:
    return None
  # Duplicated container (`httpx/httpx/_client.py` under root
  # `httpx`): the same-named outer directory is a container, not a
  # module segment — collapse consecutive repetitions of a
  # single-segment root so naming mints `httpx._client`, never
  # `httpx.httpx._client`.
  if best_len == 1:
    while (best_start + 1 < len(parts) and parts[best_start + 1] == parts[best_start]):
      best_start += 1
  return ".".join(parts[best_start:])


def _python_rel_paths(package_root):
  """Sorted package-root-relative ``.py`` paths under ``package_root``.

  Walks only the directories detection needs — the tree root and a
  ``src/`` container when present — with the conventional
  never-importable directories (``.git``, ``venv``, caches, …)
  pruned. Filesystem failures degrade to "no evidence" rather than
  crashing adapter construction on a foreign tree.
  """
  found = []
  for container in (package_root,):
    if not os.path.isdir(container):
      continue
    for dirpath, dirnames, filenames in os.walk(container):
      dirnames[:] = [
          name for name in dirnames
          if name not in _SKIP_DIRS and not name.startswith(".")
      ]
      for filename in filenames:
        if filename.endswith(".py"):
          relative = os.path.relpath(os.path.join(dirpath, filename), package_root)
          found.append(relative.replace(os.sep, "/"))
  return sorted(found)


#: Directory names detection never descends into: VCS metadata,
#: virtualenvs, caches, and build output — their ``.py`` files are
#: not this package's importable code.
_SKIP_DIRS = frozenset([
    ".git",
    ".hg",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    "node_modules",
    "build",
    "dist",
])


def _declared_roots(package_root, rel_paths):
  """Manifest-declared roots the tree actually backs.

  Reads the package's own build manifests — hatchling
  ``packages``, setuptools ``packages``/``package-dir``, poetry
  ``packages.include`` — and keeps spellings of the form ``<root>``
  (at the tree root) or ``<prefix>/<root>`` (under a ``package-dir``
  prefix) that have files backing them. Detection owns manifest
  reading for its language; the generic loader no longer
  interprets Python roots.
  """
  spellings = []
  spellings.extend(_pyproject_declared(package_root))
  spellings.extend(_setup_py_declared(package_root))
  hints = []
  for spelling in spellings:
    parts = [part for part in spelling.strip().strip("/").split("/") if part]
    if len(parts) == 1:
      hints.append((parts[0], ""))
    elif len(parts) == 2:
      hints.append((parts[1], parts[0] + "/"))
  surviving = []
  for name, prefix in hints:
    if not _is_valid_import_root(name):
      continue
    if any(
        path.startswith(prefix + name + "/") or path == prefix + name + ".py"
        for path in rel_paths):
      surviving.append(name)
  return tuple(sorted(set(surviving)))


def _pyproject_declared(package_root):
  """``packages`` spellings declared in the root ``pyproject.toml``."""
  path = os.path.join(package_root, "pyproject.toml")
  if not os.path.isfile(path):
    return ()
  try:
    with open(path, "rb") as handle:
      import tomllib
      document = tomllib.load(handle)
  except Exception:
    return ()
  if not isinstance(document, dict):
    return ()
  spellings = []
  tool = document.get("tool")
  if isinstance(tool, dict):
    hatch = tool.get("hatch")
    if isinstance(hatch, dict):
      build = hatch.get("build")
      targets = build.get("targets") if isinstance(build, dict) else None
      wheel = targets.get("wheel") if isinstance(targets, dict) else None
      packages = wheel.get("packages") if isinstance(wheel, dict) else None
      if isinstance(packages, list):
        spellings.extend(item for item in packages if isinstance(item, str))
    setuptools = tool.get("setuptools")
    if isinstance(setuptools, dict):
      package_dir = setuptools.get("package-dir")
      if not isinstance(package_dir, dict):
        package_dir = {}
      # `package-dir` maps package names to source directories and
      # the "" key is the default prefix for every listed package —
      # so `packages = ["pkg"]` + `package-dir = {"" = "src"}` names
      # the on-disk `src/pkg`, not the root `src`.
      default_prefix = package_dir.get("")
      if not isinstance(default_prefix, str):
        default_prefix = ""
      default_prefix = default_prefix.strip().strip("/")
      packages = setuptools.get("packages")
      if isinstance(packages, list):
        for item in packages:
          if not isinstance(item, str):
            continue
          explicit = package_dir.get(item)
          if isinstance(explicit, str) and explicit.strip().strip("/"):
            spellings.append(f"{explicit.strip().strip('/')}/{item}")
          elif default_prefix:
            spellings.append(f"{default_prefix}/{item}")
          else:
            spellings.append(item)
      for name, directory in package_dir.items():
        if not name or not isinstance(directory, str):
          continue
        directory = directory.strip().strip("/")
        if directory:
          spellings.append(f"{directory}/{name}")
  poetry = tool.get("poetry") if isinstance(tool, dict) else None
  if isinstance(poetry, dict):
    packages = poetry.get("packages")
    if isinstance(packages, list):
      for entry in packages:
        if isinstance(entry, dict) and isinstance(entry.get("include"), str):
          spellings.append(entry["include"])
        elif isinstance(entry, str):
          spellings.append(entry)
  return tuple(spellings)


def _setup_py_declared(package_root):
  """``package_dir``/``packages`` spellings declared in ``setup.py``."""
  path = os.path.join(package_root, "setup.py")
  if not os.path.isfile(path):
    return ()
  try:
    with open(path, "rb") as handle:
      source = handle.read().decode("utf-8", errors="replace")
    tree = ast.parse(source)
  except Exception:
    return ()
  packages = []
  package_dir = {}
  for node in ast.walk(tree):
    if not isinstance(node, ast.Assign):
      continue
    for target in node.targets:
      if not (isinstance(target, ast.Name) and
              target.id in ("package_dir", "packages")):
        continue
      try:
        value = ast.literal_eval(node.value)
      except Exception:
        continue
      if target.id == "packages" and isinstance(value, (list, tuple)):
        packages.extend(item for item in value if isinstance(item, str))
      elif target.id == "package_dir" and isinstance(value, dict):
        package_dir.update({
            name: directory
            for name, directory in value.items()
            if isinstance(name, str) and isinstance(directory, str)
        })
  # Same combination as the pyproject reader: listed packages take
  # the `package_dir` default ("") prefix when they have no explicit
  # entry; explicit entries name their own on-disk location.
  default_prefix = package_dir.get("")
  default_prefix = (default_prefix.strip().strip("/") if isinstance(
      default_prefix, str) else "")
  spellings = []
  for item in packages:
    explicit = package_dir.get(item)
    if isinstance(explicit, str) and explicit.strip().strip("/"):
      spellings.append(f"{explicit.strip().strip('/')}/{item}")
    elif default_prefix:
      spellings.append(f"{default_prefix}/{item}")
    else:
      spellings.append(item)
  for name, directory in package_dir.items():
    if not name:
      continue
    directory = directory.strip().strip("/")
    if directory:
      spellings.append(f"{directory}/{name}")
  return tuple(spellings)


def _observed_roots(package_root, rel_paths):
  """Roots evidenced by the package importing itself.

  Every top-level name the package's own sources import that also
  exists on disk — a directory (file-backed) at the tree root or
  under ``src/``, or a bare module — is observed import evidence.
  A candidate whose directory sits directly under a single
  container directory shared by all candidates collapses that
  container: ``httpx/httpx/…`` makes ``httpx`` the root, never
  ``httpx.httpx`` (duplication is a detection outcome here, not a
  special case in naming). Names that are stdlib or third-party
  spellings without on-disk backing never count.
  """
  present = set()
  for path in rel_paths:
    parts = path.split("/")
    if len(parts) == 1:
      candidate = parts[0][:-3]
      if _is_valid_import_root(candidate):
        present.add(candidate)
      continue
    present.add(parts[0])
    if parts[0] == "src" and len(parts) >= 2:
      present.add(parts[1])
  stdlib = set(sys.stdlib_module_names) if hasattr(sys,
                                                   "stdlib_module_names") else set()
  imported = _self_import_names(package_root, rel_paths)
  observed = sorted(name for name in imported
                    if name in present and _is_valid_import_root(name) and
                    name not in stdlib and name not in _NON_IMPORT_ROOT_DIRS)
  if not observed:
    return ()
  # Duplication as a detection outcome: a candidate whose package
  # directory is nested inside a same-named container directory
  # (`httpx/httpx/...`) is still just root `httpx` — detection
  # reports the name once, and `_resolve_module` collapses the
  # duplicated segment when naming. (`src/<root>/` containers need
  # no collapse: resolution already starts at the root segment.)
  return tuple(observed)


def _self_import_names(package_root, rel_paths):
  """Top-level names imported by the package's own ``.py`` sources.

  Reads absolute ``import x[.y]`` / ``from x[.y] import …`` spellings
  from every collected source (relative imports carry no root
  evidence). Unreadable files contribute nothing. This is evidence
  gathering only — the caller cross-checks each name against the
  on-disk tree, so third-party spellings never become roots.
  """
  names = set()
  pattern = re.compile(r"^\s*(?:import|from)\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)
  for rel_path in rel_paths:
    path = os.path.join(package_root, *rel_path.split("/"))
    try:
      with open(path, "rb") as handle:
        text = handle.read().decode("utf-8", errors="replace")
    except OSError:
      continue
    for match in pattern.finditer(text):
      names.add(match.group(1))
  return names


class _ModuleHeaderData:
  """Internal carrier for `_collect_header` results before wrapping."""

  __slots__ = ("import_lines", "bindings", "constants", "symbols")

  def __init__(self, import_lines, bindings, constants, symbols):
    self.import_lines = import_lines
    self.bindings = bindings
    self.constants = constants
    self.symbols = symbols


class PythonAdapter(LanguageAdapter):
  """tree-sitter-python extractor; see module docstring for semantics.

  The adapter also implements this language's import grammar for every
  downstream stage (see ``base.LanguageAdapter`` for the hook
  contract):

  * ``import_roots`` — first dotted segment (``x.y`` matches ``x``).
  * ``BUILTIN_ROOTS`` — :data:`sys.stdlib_module_names`, the authority
    for the gate's KNOWN verdict.
  * ``normalize_root`` — lowercase plus ``-``→``_``; dashes appear in
    dist names but never inside import statements.
  * ``local_module_names`` — the workspace-relative file path *is* the
    import path: ``a/b/c.py`` is importable as ``a.b.c``.
  * ``lane_key`` — the bare root; Python verdict keys and websearch
    lanes carry no prefix.
  * ``search_query`` — ``"<root> python library <apis>"``.
  * ``IMPORT_GROUPS`` — the single ``python`` group: every import
    statement contributes one root string.
  * ``module_prefix`` — the dotted module path of a file (``pkg.mod``
    for ``pkg/mod.py``); the call graph's module-scope candidate
    enumeration reuses this so resolution and naming agree.
  """

  LANGUAGE_NAME = "python"
  EXTENSIONS = (".py",)
  IMPORT_GROUPS = ("python",)
  MANIFEST_KINDS = ("pyproject", "setup_py")
  BUILTIN_ROOTS = frozenset(sys.stdlib_module_names)

  @staticmethod
  def is_builtin_import(raw_import, roots, system_dirs=None):
    """Whether one import names the standard library.

    Consulted after every root failed the local/index/registry ladder,
    so a package intentionally shadowing a stdlib name (a local
    ``json/`` directory) resolves INTERNAL first — matching Python's
    own sys.path semantics.

    ``system_dirs`` is the C++ case-2 directory probe threaded through
    the shared gate; the Python ladder's third rung IS the authoritative
    authority (``sys.stdlib_module_names``), so the parameter is
    accepted-and-ignored here for signature compatibility.
    """
    del raw_import, system_dirs
    return bool(roots) and roots[0] in PythonAdapter.BUILTIN_ROOTS

  def local_module_names(self, rel_path, package_root):
    """Dotted module paths one workspace-relative ``.py`` file creates.

    ``a/b/c.py`` is importable as ``a.b.c`` (plus every enclosing
    package prefix), and ``a/b/__init__.py`` collapses to ``a.b`` —
    the package-marker convention that distinguishes Python module
    paths from filesystem paths. Paths are phrased against the
    instance's detected ``package_roots``: in a ``src``-layout
    package rooted at ``pkg``, ``src/pkg/mod.py`` contributes
    ``pkg``/``pkg.mod``, never ``src.…`` — import statements resolve
    to the root, not to the directory that happens to contain it.
    A file under no detected root contributes nothing (the honest
    answer: no import can spell it). ``package_root`` is accepted
    for interface parity; the instance is already path-bound.

    ``rel_path`` is always ``.py``-suffixed here because anchors are
    contributed per routed adapter.
    """
    del package_root
    module = _resolve_module(rel_path, self.package_roots)
    if module is None:
      return set()
    parts = module.split(".")
    return {".".join(parts[:depth]) for depth in range(1, len(parts) + 1)}

  def module_prefix(self, file_path):
    """Dotted module path from a package-root-relative ``.py`` path.

    ``pkg/mod.py`` → ``pkg.mod``; ``pkg/__init__.py`` → ``pkg``. Python
    qualified names are ``mod.fn``: the module prefix makes
    intra-package symbol ids unique across files (two modules both
    defining ``helper``) and gives Phase 3's import gate the exact
    dotted names import statements resolve to.

    Phrased against the instance's detected roots (see
    :meth:`local_module_names`) via the same resolver, so naming
    and resolution cannot drift. A file under no detected root
    keeps its path segments verbatim — extraction must still mint
    stable names for script-style trees with no importable root;
    :meth:`interpretation` remains the strict side (``None``).
    """
    module = _resolve_module(file_path, self.package_roots)
    if module is not None:
      return module
    stripped = file_path[:-3] if file_path.endswith(".py") else file_path
    parts = [part for part in stripped.split("/") if part]
    if parts and parts[-1] == "__init__":
      parts = parts[:-1]
    return ".".join(parts)

  @staticmethod
  def detect_import_roots(package_root):
    """Detect this package's import roots from its on-disk tree.

    Runs in ``__init__`` (via the base-class hook) against the bound
    package root — the adapter owns detection because only it knows
    Python's import semantics. Evidence is gathered in strength
    order, strongest first, and every source is consulted:

    1. *Manifest-declared* (``"manifest"``): hatchling
       ``packages``, setuptools ``packages``/``package-dir``, poetry
       ``packages.include`` in ``pyproject.toml``/``setup.py``,
       keeping only spellings the tree actually backs. A backed
       declaration is authoritative and rules exclusively — guesses
       beyond it are never consulted.
    2. *Guesses* (``"observed"`` when the package imports itself,
       else ``"derived"``), merged rather than taken first-found:
       top-level names the package's own sources actually import
       (``import httpx`` / ``from httpx import …``) that exist on
       disk at the tree root or under ``src/`` — the package
       importing itself is strong evidence a name is a root, and a
       name whose directory sits under a single container directory
       collapses that container (``httpx/httpx/…`` → root
       ``httpx``): duplication is a detection outcome, not a
       special case in naming — unioned with the layout anchors:
       the ``src/`` convention, then top-level packages/bare
       modules minus the non-import directories. A thin observed
       clue (one coincidental self-import) must never suppress the
       layout anchors; a guess only ever adds roots.

    Returns ``((), "unknown")`` when nothing is found (e.g. the
    Python adapter bound to a non-Python tree such as a C++ repo):
    detection never invents roots and never crashes on foreign
    trees.
    """
    rel_paths = _python_rel_paths(package_root)
    if not rel_paths:
      return (), "unknown"
    declared = _declared_roots(package_root, rel_paths)
    if declared:
      return declared, "manifest"
    observed = _observed_roots(package_root, rel_paths)
    derived = _src_layout_roots(rel_paths) or _anchor_roots(rel_paths)
    guessed = tuple(sorted(set(observed) | set(derived)))
    if guessed:
      return guessed, "observed" if observed else "derived"
    return (), "unknown"

  def declared_source_files(self, manifests):
    """``.py`` files under the manifest-declared package directories.

    Spellings come from the same readers detection uses
    (``_pyproject_declared`` / ``_setup_py_declared``): a one-segment
    spelling names a top-level package or module, a two-segment
    spelling a container directory plus package name. Each spelling
    expands to every ``.py`` beneath its directory; a spelling the
    tree does not back contributes nothing. ``None`` when no manifest
    declared anything (or nothing survived) — the tree walk then
    stands. ``manifests`` is consulted only to confirm a Python
    manifest exists; the spelling readers re-read the authoritative
    files themselves.
    """
    if not any(manifest.kind in self.MANIFEST_KINDS for manifest in manifests):
      return None
    package_root = self.package_root
    rel_paths = _python_rel_paths(package_root)
    spellings = []
    spellings.extend(_pyproject_declared(package_root))
    spellings.extend(_setup_py_declared(package_root))
    declared = set()
    for spelling in spellings:
      parts = [part for part in spelling.strip().strip("/").split("/") if part]
      if len(parts) == 1:
        prefix = ""
        name = parts[0]
      elif len(parts) == 2:
        prefix = parts[0] + "/"
        name = parts[1]
      else:
        continue
      if not _is_valid_import_root(name):
        continue
      for path in rel_paths:
        if path == prefix + name + ".py" or path.startswith(prefix + name + "/"):
          declared.add(path)
    if not declared:
      return None
    return tuple(sorted(declared))

  @staticmethod
  def interpretation(record, package):
    """Import statement derived from the package's import roots.

    The snippet is a from-import of the qualified name's leaf when
    the symbol is qualified, else a plain module import — except the
    degenerate case where the module is a single segment equal to
    the leaf (a top-level module defining a same-named symbol),
    where a plain import is the honest form. ``None`` when the path
    sits under no declared root — the honest answer, since imports
    under other roots would not resolve. Resolution uses the same
    segment resolver as naming (longest matching root segment
    anywhere in the path), so a ``src/``-layout file resolves
    exactly the module the per-file extraction minted.
    """
    coordinates = record.get("coordinates") or {}
    relative_path = coordinates.get("relative_path") or ""
    roots = list(package.get("import_roots") or [])
    module = _resolve_module(relative_path, roots)
    if module is None:
      return None
    qualified_name = record.get("qualified_name") or ""
    symbol_ref = PythonAdapter._symbol_ref_path(module, qualified_name)
    origin = package.get("import_origin") or "unknown"
    leaf = qualified_name.rsplit(".", 1)[-1] if qualified_name else ""
    # `module == leaf` covers `helpers.py` defining `helpers`: a
    # from-import of a single-segment module by its own name would
    # be circular nonsense, so the plain import wins.
    if leaf and module == leaf:
      snippet = f"import {module}"
    elif leaf:
      snippet = f"from {module} import {leaf}"
    else:
      snippet = f"import {module}"
    return {
        "kind": "import",
        "snippet": snippet,
        "symbol_ref": symbol_ref,
        "origin": origin,
    }

  @staticmethod
  def _module_path(relative_path, roots):
    """Dotted module for a `.py` path under the best-matching root.

    Kept as the resolver's public alias: segment-wise matching
    (``pkg`` does not match ``pkgx/mod.py``), longest root wins,
    ``None`` when the path sits under no declared root.
    """
    return _resolve_module(relative_path, roots)

  @staticmethod
  def _symbol_ref_path(module, qualified_name):
    """`module` + symbol leaf, without doubling an already-qualified name."""
    if not qualified_name:
      return module
    head = qualified_name.split(".")[0]
    tail = module.rsplit(".", 1)[-1]
    if qualified_name.startswith(module + "."):
      return qualified_name
    if qualified_name == module and "." in module:
      return qualified_name
    if head == tail and "." in module:
      base = module[:-(len(tail) + 1)]
      return f"{base}.{qualified_name}"
    return f"{module}.{qualified_name}"

  def parse(self, files):
    """Parse the package's Python files, one tree-sitter walk each.

    Python is semantically self-contained per file: no includes, no
    macros, no elaboration — so the whole batch is just N independent
    in-process structural walks. No worker is involved
    (``WORKER_KIND is None``); file texts come from ``parse_ctx.texts``
    when the caller pre-read them, else from disk.
    """
    texts = self.parse_ctx.texts if self.parse_ctx is not None else {}
    results = {}
    for rel in files:
      content = texts.get(rel)
      if content is None:
        full = os.path.join(self.package_root, *rel.split("/"))
        with open(full, "rb") as handle:
          content = handle.read().decode("utf-8", errors="replace")
      results[rel] = self._parse_one(rel, content)
    return results

  def _parse_one(self, file_path, content):
    """Structural walk of one file (the old per-file extraction)."""
    # tree-sitter imports are deferred: the C-extension import costs
    # ~10ms and parsing/ is imported by tools that never parse.
    from tree_sitter import Language, Parser

    parser = Parser(Language(_LANGUAGE.value))
    # Adapters operate on bytes end-to-end: tree-sitter node spans index
    # into the raw byte buffer, so slicing text is O(1) with no copies.
    source_bytes = content.encode("utf-8")
    try:
      tree = parser.parse(source_bytes)
    except Exception as exc:  # pragma: no cover - defensive
      raise ParseError(f"The tree-sitter parser failed on {file_path}: {exc}") from exc

    root = tree.root_node
    comments = self._comment_index(root, source_bytes)
    symbols = []
    # Grammar trivia: a decorated def/class is wrapped in a
    # decorated_definition node, whose decorator children must surface
    # in ExtractedSymbol.keywords and whose inner
    # def/class carries the actual span.
    for node in root.named_children:
      if node.type == "decorated_definition":
        wrapper = node
        inner = node.named_children[-1]
      elif node.type in ("function_definition", "class_definition"):
        wrapper = None
        inner = node
      else:
        continue
      module_prefix = self.module_prefix(file_path)
      if inner.type == "function_definition":
        symbols.append(
            self._extract_function(
                inner,
                source_bytes,
                file_path,
                parent=None,
                wrapper=wrapper,
                module_prefix=module_prefix,
                comments=comments,
            ))
      elif inner.type == "class_definition":
        symbols.extend(
            self._extract_class(
                inner,
                source_bytes,
                file_path,
                wrapper=wrapper,
                module_prefix=module_prefix,
                comments=comments,
            ))
    header = self._collect_header(root, source_bytes, file_path, comments)
    return ParseResult(
        symbols=symbols + header.symbols,
        module_imports=self._extract_imports(root, source_bytes),
        module_header=ModuleHeader(
            import_lines=header.import_lines,
            bindings=header.bindings,
            constants=header.constants,
        ),
    )

  def _collect_header(self, root, source, file_path, comments):
    """Module-scope context + top-level global symbols.

    Imports/includes are prompt provenance (bindings resolve aliases
    like `np` -> `numpy`); top-level assignments become ExtractedSymbols
    of kind "global" so they are searchable, whatever their mutability.
    """
    import_lines = []
    bindings = []
    global_symbols = []
    global_pairs = []
    for node in root.named_children:
      if node.type in ("import_statement", "import_from_statement"):
        import_lines.append(_node_text(node, source).strip())
        bindings.extend(self._bindings_from_import_node(node, source))
      elif node.type == "expression_statement":
        child = node.named_children[0] if node.named_children else None
        if child is not None and child.type == "assignment":
          symbol, pair = self._extract_global(child, source, file_path, comments)
          if symbol is not None:
            global_symbols.append(symbol)
            global_pairs.append(pair)
    return _ModuleHeaderData(
        import_lines=import_lines,
        bindings=bindings,
        constants=global_pairs,
        symbols=global_symbols,
    )

  def _extract_global(self, node, source, file_path, comments):
    """Top-level single-target assignment -> (symbol, (name, preview)).

    Skips tuple targets, augmented assignments, and `__all__` (the
    re-export surface is not a constant). Dunders like `__version__`
    are kept. Annotated assignments (``X: T`` / ``X: T = v``) count
    as globals too; a bare annotation has no value preview.
    """
    left = node.child_by_field_name("left")
    right = node.child_by_field_name("right")
    if left is None or left.type != "identifier":
      return None, None
    # tree-sitter-python spells ``X: T`` as an assignment with a
    # ``type`` child but no ``right`` field (bare declaration,
    # stub-style typing shims): still a module global.
    name = _node_text(left, source).strip()
    if name == "__all__":
      return None, None
    module_prefix = self.module_prefix(file_path)
    qualified = f"{module_prefix}.{name}" if module_prefix else name
    signature = _node_text(node, source).strip()
    if len(signature) > 120:
      signature = signature[:117] + "..."
    # Header pair preview is the value only; the full statement lives
    # on the symbol's signature. A bare annotation has no value.
    if right is None:
      preview = ""
    else:
      preview = " ".join(_node_text(right, source).split())
    if len(preview) > 80:
      preview = preview[:77] + "..."
    # Module globals never nest and have no calls of their own.
    symbol = ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind="global",
        qualified_name=qualified,
        signature=signature,
        relative_path=file_path,
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        ast_hash=self.normalized_hash(node, source),
        docstring="",
        leading_comments=preceding_block(comments, node.start_point[0]),
        # The value binding itself is present in source; `has_body`
        # False is reserved for declaration-only functions/methods.
        has_body=True,
    )
    return symbol, (name, preview)

  def _extract_imports(self, module_node, source):
    """Collect import statements and the binding map for call attribution.

    ``python`` roots keep the Phase 3 normalization contract (matched
    later against the Python profile's known-module allowlist):
      ``import numpy.linalg``        -> "numpy.linalg"
      ``from numpy import linalg``   -> "numpy"
      ``import pandas as pd``        -> "pandas"
      ``from x import y``            -> "x"

    Aliases are dropped from the roots deliberately: the registry matches
    the *module identity*, not the binding name, and alias text varies
    per codebase.

    ``bindings`` keeps what the roots drop — the in-file name a call site
    references, mapped to the dotted path it denotes, e.g.:
      ``import numpy.linalg``      -> "numpy=numpy"
      ``import pandas as pd``      -> "pd=pandas"
      ``from numpy import linalg`` -> "linalg=numpy.linalg"
      ``from x import y as z``     -> "z=x.y"
    Plain imports bind the name to its first component because that is
    Python's actual semantics: ``import numpy.linalg`` binds ``numpy`` to
    the package; ``numpy.linalg`` in code is attribute traversal from
    there. The usage-surface aggregator joins ``CallEdge.receiver``
    source text (``pd``, ``np.linalg``) and bare callee names against
    these bindings to attribute calls to module paths.
    """
    imports = []
    bindings = []
    for node in module_node.named_children:
      if node.type == "import_statement":
        for name in node.children_by_field_name("name"):
          if name.type == "aliased_import":
            dotted = name.child_by_field_name("name")
            dotted_text = _node_text(dotted, source).strip()
            imports.append(dotted_text)
          else:
            dotted_text = _node_text(name, source).strip()
            imports.append(dotted_text)
        bindings.extend(self._bindings_from_import_node(node, source))
      elif node.type == "import_from_statement":
        module = node.child_by_field_name("module_name")
        if module is None or module.type != "dotted_name":
          # Skip relative_import nodes (``from . import x``): relative
          # imports are intra-package wiring, not ecosystem signals —
          # Phase 3 resolves them via the package's own module table.
          continue
        module_text = _node_text(module, source).strip()
        imports.append(module_text)
        bindings.extend(self._bindings_from_import_node(node, source))
    return ModuleImports.build(imports={"python": imports}, bindings=bindings)

  def _bindings_from_import_node(self, node, source):
    """Alias-binding strings (``pd=pandas``) for one import node.

    Shared by `_extract_imports` (call attribution) and
    `_collect_header` (prompt provenance) so both agree on the map.
    """
    bindings = []
    if node.type == "import_statement":
      for name in node.children_by_field_name("name"):
        if name.type == "aliased_import":
          dotted = name.child_by_field_name("name")
          alias = name.child_by_field_name("alias")
          dotted_text = _node_text(dotted, source).strip()
          bindings.append(f"{_node_text(alias, source).strip()}={dotted_text}")
        else:
          dotted_text = _node_text(name, source).strip()
          # Python semantics: a plain import binds its first component;
          # ``numpy.linalg`` in code is attribute traversal from there.
          bindings.append(f"{dotted_text.split('.')[0]}="
                          f"{dotted_text.split('.')[0]}")
    elif node.type == "import_from_statement":
      module = node.child_by_field_name("module_name")
      if module is None or module.type != "dotted_name":
        return bindings
      module_text = _node_text(module, source).strip()
      for child in node.named_children:
        if child.id == module.id:
          continue
        if child.type == "aliased_import":
          name = child.child_by_field_name("name")
          alias = child.child_by_field_name("alias")
          bindings.append(f"{_node_text(alias, source).strip()}="
                          f"{module_text}.{_node_text(name, source).strip()}")
        elif child.type == "dotted_name":
          name_text = _node_text(child, source).strip()
          bindings.append(f"{name_text}={module_text}.{name_text}")
    return bindings

  def _extract_function(self,
                        node,
                        source,
                        file_path,
                        parent,
                        wrapper=None,
                        module_prefix="",
                        comments=()):
    """Build one ExtractedSymbol for a function_definition node."""
    name = _node_text(node.child_by_field_name("name"), source)
    # Signature text is whitespace-normalized: the signature feeds
    # embeddings and summaries, where ``f( x,  y )`` and ``f(x, y)``
    # must be identical.
    parameters = " ".join(
        _node_text(node.child_by_field_name("parameters"), source).split())
    # Module-level defs carry the dotted module prefix (``mod.fn``);
    # methods nest under the (already prefixed) class.
    qualified = (f"{parent.qualified_name}.{name}" if parent else
                 (f"{module_prefix}.{name}" if module_prefix else name))
    # The definition span must include decorator lines: they are part of
    # the symbol's source snapshot and fetch_symbol_source output.
    start = wrapper.start_point[0] if wrapper else node.start_point[0]
    return ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind="method" if parent else "function",
        qualified_name=qualified,
        signature=f"{name}{parameters}",
        relative_path=file_path,
        # tree-sitter rows are 0-based; ExtractedSymbol spans are
        # 1-based inclusive, matching SourceCoordinate.
        start_line=start + 1,
        end_line=node.end_point[0] + 1,
        ast_hash=self.normalized_hash(node, source),
        docstring=_docstring_of(node, source),
        leading_comments=preceding_block(comments, (wrapper or node).start_point[0]),
        parent_symbol_id=parent.symbol_id if parent else None,
        calls=tuple(self._collect_calls(node, source)),
        dynamic_calls=tuple(self._collect_dynamic_calls(node, source)),
        keywords=self._keywords(wrapper if wrapper else node, source),
    )

  def _extract_class(self,
                     node,
                     source,
                     file_path,
                     wrapper=None,
                     module_prefix="",
                     comments=()):
    """Build the class ExtractedSymbol followed by its methods.

    Args:
      module_prefix: Dotted module path (see `module_prefix`); the
        class qualified name becomes ``mod.Name`` so symbol ids are
        unique across modules (``mod.fn`` naming).
    """
    name = _node_text(node.child_by_field_name("name"), source)
    dotted_name = f"{module_prefix}.{name}" if module_prefix else name
    class_symbol = ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=dotted_name),
        kind="class",
        qualified_name=dotted_name,
        signature=name,
        relative_path=file_path,
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        ast_hash=self.normalized_hash(node, source),
        docstring=_docstring_of(node, source),
        leading_comments=preceding_block(comments, (wrapper or node).start_point[0]),
        calls=tuple(self._collect_calls(node, source)),
        keywords=self._keywords(node, source),
    )
    body = node.child_by_field_name("body")
    methods = []
    if body is not None:
      for child in body.named_children:
        # Same decorated_definition unwrapping as the per-file walk: class
        # bodies wrap decorated methods identically (probe: wrapper
        # carries decorator children, the def is the last child).
        if child.type == "decorated_definition":
          inner = child.named_children[-1]
          if inner.type == "function_definition":
            methods.append(
                self._extract_function(
                    inner,
                    source,
                    file_path,
                    parent=class_symbol,
                    wrapper=child,
                    module_prefix=module_prefix,
                    comments=comments,
                ))
        elif child.type == "function_definition":
          methods.append(
              self._extract_function(
                  child,
                  source,
                  file_path,
                  parent=class_symbol,
                  module_prefix=module_prefix,
                  comments=comments,
              ))
    return [class_symbol, *methods]

  def _keywords(self, node, source):
    """Decorators worth surfacing in summaries as keywords.

    Decorators live on the *decorated_definition* wrapper (grammar
    shape: ``decorated_definition(decorator, function_definition)``).
    Note: in the tree-sitter-python grammar the ``decorator`` child has
    *no field name*, so we must match by node type rather than
    ``children_by_field_name`` — a bare ``function_definition`` (no
    wrapper) simply yields no keywords.
    """
    keywords = []
    for decorator in node.named_children:
      if decorator.type == "decorator":
        text = _node_text(decorator, source).strip().lstrip("@")
        keywords.append(text)
    return keywords

  def _collect_calls(self, node, source):
    """Walk the definition body recording statically resolvable calls.

    See module docstring for the classification rules. The walk skips
    nested defs/classes: their calls belong to *their* symbols, not this
    one (extracted separately).
    """
    calls = []
    stack = [node.child_by_field_name("body")]
    while stack:
      current = stack.pop()
      for child in current.named_children:
        if child.type in ("function_definition", "class_definition"):
          continue  # nested scope: another symbol owns these calls
        if child.type == "call":
          calls.append(self._classify_call(child, source))
        if child.type == "decorated_definition":
          continue  # decorator call sites are recorded via keywords
        stack.append(child)
    return calls

  def _classify_call(self, call_node, source):
    """Map one ``call`` node to a CallEdge with the right call_kind."""
    callee = call_node.child_by_field_name("function")
    callee_text = _node_text(callee, source).strip()
    if callee.type == "attribute":
      receiver_node = callee.child_by_field_name("object")
      receiver = _node_text(receiver_node, source).strip()
      method = _node_text(callee.child_by_field_name("attribute"), source)
      if receiver == "self":
        return CallEdge(receiver=receiver, callee_name=method, call_kind="self")
      return CallEdge(receiver=receiver, callee_name=method, call_kind="attribute")
    # Bare name: ``helper()`` or ``MyClass()`` — resolution deferred.
    return CallEdge(callee_name=callee_text, call_kind="plain")

  def _collect_dynamic_calls(self, node, source):
    """Find ``self.<attr>.<method>()`` chains: dynamism by construction.

    ``self.method()`` is resolvable, but ``self.helper.method()`` is not:
    ``helper`` is an attribute set at runtime to any number of types. We
    record the receiver expression + method name so the Phase 3 gate can
    bind candidates from intra-package symbols.
    """
    dynamics = []
    stack = [node.child_by_field_name("body")]
    while stack:
      current = stack.pop()
      for child in current.named_children:
        if child.type in ("function_definition", "class_definition"):
          continue
        if child.type == "call":
          callee = child.child_by_field_name("function")
          if callee.type == "attribute":
            receiver_node = callee.child_by_field_name("object")
            receiver = _node_text(receiver_node, source).strip()
            if receiver.startswith("self.") and receiver != "self":
              dynamics.append(
                  DynamicCall(
                      receiver_expr=receiver,
                      method_name=_node_text(callee.child_by_field_name("attribute"),
                                             source),
                  ))
        stack.append(child)
    return dynamics

  def _comment_index(self, root, source):
    """Every comment node in the file as (start, end, lines), 0-based.

    Built once per file by a recursive walk; ``preceding_block`` then
    answers per-symbol queries by line adjacency. Comments inside a
    definition are indexed too — they simply never end immediately
    above another definition's start, so they attach to nothing.
    """
    comments = []
    stack = [root]
    while stack:
      node = stack.pop()
      if node.type == "comment":
        comments.append((
            node.start_point[0],
            node.end_point[0],
            normalize_python_comment(_node_text(node, source)),
        ))
        continue
      stack.extend(node.named_children)
    comments.sort(key=lambda item: item[0])
    return comments


def _docstring_of(node, source):
  """First statement string literal of a def/class body, or ""."""
  body = node.child_by_field_name("body")
  if body is None or body.named_child_count == 0:
    return ""
  first = body.named_children[0]
  if first.type == "expression_statement" and first.named_child_count:
    expr = first.named_children[0]
    if expr.type == "string":
      text = _node_text(expr, source)
      # Docstrings are string literals; literal_eval decodes prefixes and
      # escapes (r"raw", b"", f-strings fall back to the raw source).
      try:
        return str(ast.literal_eval(text)).strip()
      except (ValueError, SyntaxError):
        return text.strip()
  return ""


class _Language:
  """Lazy tree-sitter Language loader; keeps import cost off module load."""

  def __init__(self):
    self._loaded = None

  @property
  def value(self):
    if self._loaded is None:
      import tree_sitter_python

      self._loaded = tree_sitter_python.language()
    return self._loaded


_LANGUAGE = _Language()
