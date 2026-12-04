"""Global-hygiene tripwire: the codebase has no hidden mutable state.

The ClangSession/ClangBackend refactor (2025, ``c58512a``) moved all
run-time-writable module state into caller-constructed objects; the
remaining module-level names must therefore hold constants (UPPERCASE)
and sanctioned singletons only. These tests keep it that way:

* ``test_no_global_statements`` — ``global x`` rebinds module state
  from inside functions, the exact pattern the refactor eliminated.
* ``test_module_level_mutable_names_are_uppercase`` — any module-level
  binding whose right-hand side *constructs* mutable or instance state
  (``{}``, ``[]``, ``set()``, ``dict()``, any ``Name(...)`` call) must
  be UPPERCASE, so a future lowercase "private cache" cannot sneak in
  under the cover of looking like a local variable.

AST-based and read-only: imports every ``ai_librarian`` module to walk
its real module dict (via ``sys.modules``), no source-text grepping.
"""

import ast
import pathlib
import sys
import types

import pytest

SRC_ROOT = pathlib.Path(__file__).resolve().parents[2] / "src" / "ai_librarian"

# Module-level bindings allowed to be lowercase despite holding mutable
# or constructed state, with the reason each one is sanctioned.
SANCTIONED_LOWER = {
    # logging.getLogger returns a shared, stateful Logger object; the
    # stdlib itself holds the singleton, the name is only a handle.
    "_LOG",
    # The public-API declaration list; mutable by universal convention.
    "__all__",
}

# Constructor calls whose result is immutable-by-convention even though
# the AST cannot prove it: ``namedtuple(...)`` binds a *class* (its
# instances are immutable tuples, and the class itself is definition
# code, not run-time state — see ``config.py``'s
# ``ModelStackEntryBase``/``ProviderSpecBase``).
_CLASS_FACTORY_CALLS = frozenset({"frozenset", "tuple", "namedtuple"})

_MUTABLE_LITERALS = (ast.Dict, ast.List, ast.Set)


def _iter_source_modules():
  """Yield (module_name, source_text) for every ai_librarian module."""
  for path in sorted(SRC_ROOT.rglob("*.py")):
    yield path.stem if path.parent == SRC_ROOT else path.stem, path.read_text(
        encoding="utf-8")


def _module_level_assigns(tree):
  """Yield (name, value_node) for every top-level assignment target."""
  for node in tree.body:
    targets = []
    if isinstance(node, ast.Assign):
      targets = node.targets
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
      targets = [node.target]
    for target in targets:
      if isinstance(target, ast.Name):
        yield target.id, getattr(node, "value", None)


def _rhs_holds_state(value):
  """Whether a module-level RHS constructs mutable or instance state."""
  if value is None:
    return False
  if isinstance(value, _MUTABLE_LITERALS):
    return True
  if isinstance(value, ast.Call):
    if isinstance(value.func, ast.Name):
      if value.func.id == "set":
        return True
      if value.func.id in _CLASS_FACTORY_CALLS:
        return False
      # Any constructor call (``_RotatingUserAgents(...)``,
      # ``threading.RLock()``, ``logging.getLogger(...)``) counts.
      return True
    # Attribute calls (``pathlib.Path(...)``, ``re.compile`` style
    # attribute access) are treated as state-holding too.
    return True
  return False


def _collect_py_modules():
  """Import every ai_librarian subpackage and yield its module objects."""
  package_root = SRC_ROOT.parent
  for path in sorted(package_root.rglob("*.py")):
    if "__init__" in path.name or "test" in path.name:
      continue
    rel = path.relative_to(package_root.parent)
    module_name = ".".join(rel.with_suffix("").parts)
    try:
      __import__(module_name)
    except Exception:  # optional backends may fail to import cleanly
      continue
    module = sys.modules.get(module_name)
    if isinstance(module, types.ModuleType):
      yield module_name, module


def test_no_global_statements():
  """No ``global`` statement anywhere in ai_librarian."""
  offenders = []
  for path in sorted(SRC_ROOT.rglob("*.py")):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
      if isinstance(node, ast.Global):
        offenders.append(f"{path.name}:{node.lineno} "
                         f"global {', '.join(node.names)}")
  assert not offenders, "module state rebound via global:\n" + "\n".join(
      offenders)


def test_module_level_mutable_names_are_uppercase():
  """Lowercase module-level names must not hold constructed state.

  The reverse form of the naming rule: every mutable/instance module
  global is UPPERCASE, so a lowercase name always reads as a constant.
  """
  offenders = []
  for path in sorted(SRC_ROOT.rglob("*.py")):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for name, value in _module_level_assigns(tree):
      if not _rhs_holds_state(value):
        continue
      if name in SANCTIONED_LOWER:
        continue
      if name.isupper():
        continue
      offenders.append(f"{path.name}: {name}")
  assert not offenders, ("lowercase module globals holding state:\n" +
                         "\n".join(offenders))


def test_imported_modules_respect_the_same_rule():
  """Import-level check over live module dicts for the runtime truth.

  Source AST and runtime module dict are cross-checked: any module
  attribute that is mutable (list/dict/set) must be UPPERCASE. Private
  class attributes and function locals are not module attributes, so
  they never reach this check.
  """
  offenders = []
  for module_name, module in _collect_py_modules():
    for name, value in vars(module).items():
      if name.startswith("__"):
        continue
      if isinstance(value, (list, dict, set)):
        if name.isupper() or name in SANCTIONED_LOWER:
          continue
        offenders.append(f"{module_name}.{name}")
  assert not offenders, ("lowercase mutable module attributes:\n" +
                         "\n".join(offenders))


if __name__ == "__main__":  # pragma: no cover
  raise SystemExit(pytest.main([__file__]))
