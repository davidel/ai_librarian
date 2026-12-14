"""Central registration bootstrap: every built-in adapter is reachable.

Public-interface tests only (the ``parsing.adapters`` bootstrap plus
the ``parsing.base`` registry facades); no adapter internals are
poked. Guards the single-registration-point contract of Step 1:
one bootstrap import/call populates the registry, in canonical
order, and further calls are no-ops.
"""

from ai_librarian.parsing.adapters import (
    adapter_classes,
    ensure_adapters_registered,
)
from ai_librarian.parsing.base import (
    REGISTRY,
    adapter_for_language,
    get_adapter,
    languages,
)


def test_bootstrap_populates_registry_in_canonical_order():
  registry = ensure_adapters_registered()
  assert registry is REGISTRY
  # Canonical order is pinned by adapter_classes(), never by
  # languages(): registry order is import order, which depends on
  # which adapter module a process imported first (in this test
  # process, an earlier-collected module imported cpp_adapter).
  assert set(languages()) == {"python", "cpp", "sv"}
  assert [cls.LANGUAGE_NAME for cls in adapter_classes()] == ["python", "cpp", "sv"]


def test_bootstrap_is_idempotent():
  ensure_adapters_registered()
  before = languages()
  ensure_adapters_registered()
  assert languages() == before


def test_extension_and_language_dispatch_after_bootstrap():
  ensure_adapters_registered()
  assert get_adapter("module.py") is not None
  assert get_adapter("module.cpp") is not None
  assert get_adapter("header.hpp") is not None
  assert get_adapter("rtl/top.sv") is not None
  assert get_adapter("rtl/defs.svh") is not None
  assert adapter_for_language("python") is not None
  assert adapter_for_language("cpp") is not None
  assert adapter_for_language("sv") is not None
  assert get_adapter("notes.txt") is None


def test_dispatch_agrees_on_adapter_identity():
  ensure_adapters_registered()
  for adapter_cls in adapter_classes():
    assert adapter_for_language(adapter_cls.LANGUAGE_NAME) is adapter_cls
    for extension in adapter_cls.EXTENSIONS:
      assert get_adapter(f"file{extension}") is adapter_cls
