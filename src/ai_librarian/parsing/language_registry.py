"""Language registration: adapters and profiles, one bootstrap.

This module is the *sole* registration point for per-language plugin
state. Importing it (or a module that imports it) and calling
:func:`ensure_registered` once populates both process-wide tables:

  REGISTRY   — `LanguageAdapter` classes (moved verbatim from
    ``parsing.base``, which keeps only the adapter contract itself).
  PROFILES   — `LanguageProfile` classes: the home for language-specific
    knowledge that is *not* parsing behavior. Today that is the curated
    known-modules allowlist consumed by the import gate; tomorrow it can
    carry builtin-module sets, lane-key syntax rules, install-spec
    naming, or any other per-language facts — without touching shared
    code.

To add a language: write its adapter (and profile, if it has curated
knowledge) under ``parsing/<lang>/``, register both from
``parsing/<lang>/register.py``, add its tag to ``models.LANGUAGE_TAGS``,
and add its register-module import to :func:`ensure_registered`. No
downstream stage (source loading, parsing, gating, fetching) edits a
closed list of languages ever again.

Canonical language ORDER is load-bearing: consumers that fold over
the built-in languages (e.g. ``source_loader``'s language detection,
whose first element is the package's primary language) rely on Python
preceding C++. The order is pinned by exactly one statement — the
register-module import sequence inside :func:`ensure_registered` —
and is never duplicated as data: ``canonical_languages()`` derives it
from the registry's registration order (deterministic because
bootstrap itself is deterministic and idempotent).

Profiles and the registry share this module so that one import wires a
language's *entire* registration; a profile must never import an
adapter (and vice versa beyond the shared base contract), keeping both
tables usable before any parsing machinery is loaded.
"""

import enum

__all__ = [
    "AdapterRegistry",
    "LanguageProfile",
    "ModuleClassification",
    "PROFILES",
    "REGISTRY",
    "adapter_classes",
    "adapter_for_language",
    "canonical_languages",
    "ensure_registered",
    "get_adapter",
    "languages",
    "profile_for_language",
    "register_adapter",
    "register_profile",
]

# --------------------------------------------------------------------------
# Adapter registry (moved verbatim from parsing.base)
# --------------------------------------------------------------------------


class AdapterRegistry:
  """Process-wide plugin table for language adapters.

  This is a **singleton** (the sanctioned kind of module-level state,
  alongside constants and locks): the ``@register_adapter`` decorator
  must bind adapter classes at *import* time, and consumers as diverse
  as the pipeline, the symbol graph, the source loader and the data
  models read the table lazily — none of them can receive an injected
  instance. What the singleton guarantees is a single source of truth:
  exactly one adapter class per language tag, registered exactly once,
  visible process-wide.

  Responsibilities:

  * ``for_language``: look up an adapter by its language tag — the
    entry point used by the gate, websearch and query stages that hold
    a language *name* (never a file path).
  * ``for_file``: look up an adapter by file extension. The mapping
    comes from the adapter's own ``EXTENSIONS`` tuple; the loader never
    hardcodes an extension table.
  * ``language_names``: the registration-ordered view used for stats
    and diagnostics (registration order == canonical import order
    because ``ensure_registered`` imports the register modules in the
    pinned order below).
  """

  def __init__(self):
    self._by_language = {}
    self._by_extension = {}
    self._language_order = []

  def register_language(self, adapter_cls):
    """Bind one adapter class; its language tag and extensions join
    the lookup tables.

    Duplicate language tags raise: re-registration would silently
    change which class owns a language process-wide, and the singleton
    has no per-instance isolation to catch that later.
    """
    language = adapter_cls.LANGUAGE_NAME
    if language in self._by_language:
      raise ValueError(f"adapter for language {language!r} already registered: "
                       f"{self._by_language[language].__name__}")
    for extension in adapter_cls.EXTENSIONS:
      if extension in self._by_extension:
        raise ValueError(f"extension {extension!r} already claimed by "
                         f"{self._by_extension[extension].__name__}")
      self._by_extension[extension] = adapter_cls
    self._by_language[language] = adapter_cls
    self._language_order.append(language)
    return adapter_cls

  def for_language(self, language_name):
    """Return the adapter class bound to a language *name* (or None)."""
    return self._by_language.get(language_name)

  def for_file(self, file_path):
    """Return the adapter class bound to ``file_path``'s extension."""
    dot = file_path.rfind(".")
    if dot < 0:
      return None
    return self._by_extension.get(file_path[dot:])

  def language_names(self):
    """Registered language names, in registration order."""
    return tuple(self._language_order)


#: The singleton instance (see the class docstring for why a module
#: home is required and why it is sanctioned state).
REGISTRY = AdapterRegistry()


def register_adapter(adapter_cls):
  """Decorator binding an adapter class into the language-keyed registry."""
  return REGISTRY.register_language(adapter_cls)


def adapter_for_language(language_name):
  """Return the adapter class bound to a language *name* (or None)."""
  return REGISTRY.for_language(language_name)


def languages():
  """Registered language names, in registration order."""
  return REGISTRY.language_names()


def get_adapter(file_path):
  """Return the adapter class bound to ``file_path``'s extension (or None)."""
  return REGISTRY.for_file(file_path)


# --------------------------------------------------------------------------
# Language profiles
# --------------------------------------------------------------------------


class ModuleClassification(enum.Enum):
  """Verdict of a profile's known-module lookup.

  Attributes:
    KNOWN: The module root matches the profile's curated allowlist.
    UNLISTED: No match — stdlib, internal, typo, or genuinely unknown;
      the profile makes no claim, the import gate resolves it.
  """

  KNOWN = enum.auto()
  UNLISTED = enum.auto()


class LanguageProfile:
  """Home for language-specific knowledge beyond parsing behavior.

  A profile is static, curated configuration for one language tag: the
  import gate and websearch lanes consult it instead of hardcoding
  per-language facts in shared code. Today's single member is the
  known-modules allowlist; future members (builtin-module sets,
  lane-key syntax, install-spec naming) slot in as new methods without
  touching this base's consumers.

  Subclasses must set ``language`` to a tag in ``models.LANGUAGE_TAGS``.
  Registering a profile for a language that already has one raises —
  like adapter registration, the tables are single-owner by contract.

  The default implementation classifies everything UNLISTED: the
  import gate must never crash on a language without curated knowledge
  (UNLISTED is "no claim", which is exactly right there).
  """

  #: Canonical language tag (``models.LANGUAGE_TAGS`` member).
  language = None

  @classmethod
  def classify_module(cls, module_root):
    """Classify one module root as KNOWN or UNLISTED.

    Args:
      module_root: The leftmost import segment as normalized by the
        language's adapter (``numpy`` from ``numpy.linalg``; ``std``
        from ``std::vector``).

    Returns:
      ModuleClassification: KNOWN if the root is in the curated
      allowlist, UNLISTED otherwise (never raises; empty input is
      UNLISTED).
    """
    del module_root
    return ModuleClassification.UNLISTED

  @classmethod
  def known_modules(cls):
    """The curated allowlist as a frozenset (for stats/curation)."""
    return frozenset()


class ProfileRegistry:
  """Process-wide table of `LanguageProfile` classes, keyed by tag.

  Singleton for the same reasons as `AdapterRegistry`: profiles bind at
  import time and are read lazily by stages that cannot receive an
  injected instance.
  """

  def __init__(self):
    self._by_language = {}
    self._language_order = []

  def register_profile(self, profile_cls):
    """Bind one profile class keyed by its ``language`` tag."""
    language = profile_cls.language
    if language in self._by_language:
      raise ValueError(f"profile for language {language!r} already registered: "
                       f"{self._by_language[language].__name__}")
    self._by_language[language] = profile_cls
    self._language_order.append(language)
    return profile_cls

  def for_language(self, language_name):
    """Return the profile class for a language tag.

    Unknown tags fall back to the base `LanguageProfile` (all UNLISTED)
    instead of raising: classification is a hot path in the import
    gate, and "no curated knowledge" is a normal, expected state.
    """
    return self._by_language.get(language_name) or LanguageProfile

  def language_names(self):
    """Languages with a registered profile, in registration order."""
    return tuple(self._language_order)


#: The profile singleton (see class docstring).
PROFILES = ProfileRegistry()


def register_profile(profile_cls):
  """Decorator binding a profile class into the language-keyed table."""
  return PROFILES.register_profile(profile_cls)


def profile_for_language(language_name):
  """Return the profile class for a language tag (base class if none)."""
  return PROFILES.for_language(language_name)


# --------------------------------------------------------------------------
# Bootstrap
# --------------------------------------------------------------------------


def ensure_registered():
  """Import every built-in language's register module, canonical order.

  Each ``parsing/<lang>/register.py`` runs its ``@register_adapter``
  and ``@register_profile`` decorators at import time, populating both
  ``REGISTRY`` and ``PROFILES``. Idempotent: Python's import machinery
  caches the register modules, so repeats are dict lookups. The tables
  are static plugin state, never per-run context, and must not be
  mutated after import.

  The import sequence below IS the canonical language order
  (see module docstring): JS precedes C++ so a mixed JS/C++ tree
  (both manifests present) prefers JS as primary; TS rides the JS
  ecosystem (same npm lane) but registers under its own ``ts`` tag so
  packages and symbols stay per-language; Python stays first so
  existing Python-primary repos are unaffected. Adding a language =
  adding its register import here, in the intended position.

  Returns:
    tuple: ``(REGISTRY, PROFILES)``, both fully populated.
  """
  # Local imports: the register modules import this package's names,
  # so a module-level import would be circular.
  from ai_librarian.parsing.python import register as _python_register
  from ai_librarian.parsing.js import register as _js_register
  from ai_librarian.parsing.ts import register as _ts_register
  from ai_librarian.parsing.cpp import register as _cpp_register
  from ai_librarian.parsing.rust import register as _rust_register
  from ai_librarian.parsing.sv import register as _sv_register

  del (_python_register, _js_register, _ts_register, _cpp_register, _rust_register,
       _sv_register)  # import side effect
  return REGISTRY, PROFILES


def canonical_languages():
  """Built-in languages in canonical (registration) order.

  Bootstraps first so the answer is deterministic regardless of which
  module a caller touched first: registration order is set by the
  import sequence in :func:`ensure_registered` (see module docstring).
  """
  ensure_registered()
  return REGISTRY.language_names()


def adapter_classes():
  """Built-in adapter classes in canonical order.

  Returns:
    tuple[type, ...]: Adapter classes ordered per
    :func:`canonical_languages`.
  """
  ensure_registered()
  return tuple(REGISTRY.for_language(name) for name in canonical_languages())
