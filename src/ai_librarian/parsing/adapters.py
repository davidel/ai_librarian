"""Central adapter registration bootstrap.

Importing an adapter module runs its ``@register_adapter``
decorator, which binds the class into ``parsing.base.REGISTRY`` at
import time. Nothing else in the codebase joins that table by hand:
callers that need the registry populated import this module (or a
module that imports it) and call :func:`ensure_adapters_registered`
once.

This module is the *sole* registration point. To add a language:
write its adapter under ``parsing/<lang>/``, add its tag to
``models.LANGUAGE_TAGS``, import the adapter class here, and append
it to ``_ADAPTER_CLASSES``. No downstream stage (source loading,
parsing, gating, fetching) edits a closed list of languages ever
again.

``_ADAPTER_CLASSES`` order is canonical and load-bearing: consumers
that fold over the built-in adapters (e.g. ``source_loader``'s
language detection, whose first element is the package's primary
language) rely on Python preceding C++. The tuple pins that order
explicitly; it must never be derived from registry import order,
which depends on which adapter module a process happened to import
first.
"""

from ai_librarian.parsing.base import REGISTRY
from ai_librarian.parsing.cpp.cpp_adapter import CppAdapter
from ai_librarian.parsing.python.python_adapter import PythonAdapter
from ai_librarian.parsing.sv.sv_adapter import SvAdapter

__all__ = [
    "adapter_classes",
    "ensure_adapters_registered",
]

#: Built-in adapter classes in canonical order (see module docstring).
_ADAPTER_CLASSES = (PythonAdapter, CppAdapter, SvAdapter)


def ensure_adapters_registered():
  """Import every built-in adapter module; return the registry.

  Calling this function registers every built-in language adapter
  with ``parsing.base.REGISTRY``. It is idempotent: after the first
  call the registry is fully populated, and repeat calls are cheap
  no-ops. The registry is static plugin state, never per-run
  context, and must not be mutated after import.

  Returns:
    AdapterRegistry: The process-wide registry
    (``parsing.base.REGISTRY``), now fully populated.
  """
  return REGISTRY


def adapter_classes():
  """Built-in adapter classes in canonical order.

  Returns:
    tuple[type, ...]: Adapter classes ordered Python, then C++ (see
    the module docstring for why this order is pinned here rather
    than read back from the registry).
  """
  return _ADAPTER_CLASSES
