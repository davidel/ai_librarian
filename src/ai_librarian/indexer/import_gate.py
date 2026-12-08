"""The import gate: resolve raw imports to verdicts + external probing.

Language-specific import grammar (root extraction, builtin-root set,
matching normalization) lives on the per-language adapter; this module
wires the shared verdict ladder (local → indexed → registry → builtin
→ external) into it.

The mapping is built once per run (never persisted — module docstring
in pipeline.py explains why) and returned in the run stats.
"""

from __future__ import annotations

import os

from ai_librarian.parsing.base import adapter_for_language
from ai_librarian.parsing.registry import (
    EcosystemClassification,
    KnownEcosystemRegistry,
)

#: Verdicts recorded in the run stats' import mapping.
IMPORT_INTERNAL = "INTERNAL"
IMPORT_KNOWN = "KNOWN"
#: External with source found under the configured lookup paths — the
#: CLI's auto-index pass can resolve it (deps-first indexing lane).
IMPORT_EXTERNAL = "EXTERNAL"
#: External whose source cannot be located anywhere local — the lane
#: choice (websearch vs fail) decided by the gate stage and policy,
#: never by guessing.
IMPORT_EXTERNAL_UNRESOLVABLE = "EXTERNAL_UNRESOLVABLE"


def normalized_name(name):
  """Canonical package/import-root name for index and local matching.

  Lowercase with dashes mapped to underscores: dashes appear in dist
  names (``requests-toolbelt``) but never in import statements. Kept
  as a module-level helper because the gate's *index map* and the
  package-root anchor are language-independent, while per-root
  normalization during matching is adapter-owned (see
  ``ImportGate._match``).
  """
  return name.lower().replace("-", "_")


def resolve_external_source(root, source_lookup_paths):
  """Probe lookup paths for an importable root's directory (CLI parity).

  Mirrors `cli._resolve_cli_target` for non-URL candidates: a directory
  named after the root under one of the lookup paths. Returns the
  absolute probe path or None. Kept in sync with the CLI by the shared
  semantics documented in both docstrings.

  Args:
    root: first component of a dotted import (the importable name).
    source_lookup_paths: configured directories to probe (may be empty).

  Returns:
    str | None: absolute path of the located directory, else None.
  """
  for lookup_path in source_lookup_paths or ():
    probe = os.path.join(os.path.expanduser(lookup_path), root)
    if os.path.isdir(probe):
      return probe
  return None


class ImportGate:
  """Resolve raw imports to INTERNAL / KNOWN / EXTERNAL verdicts.

  Language-specific import grammar (root extraction, builtin-root set,
  matching normalization) lives on the per-language adapter; this
  class only wires the shared verdict ladder (local → indexed →
  registry → builtin → external) into it.

  The mapping is built once per run (never persisted — module
  docstring explains why) and returned in the run stats.
  """

  def __init__(self, indexed_names, system_include_dirs=None):
    self._index = {normalized_name(name): name for name in indexed_names}
    #: Case-2 directories of the three-case include rule: bracket
    #: includes whose target exists under one of these are SYSTEM
    #: (globally known package — no indexing, no websearch). The
    #: pipeline passes the clang backend's probed toolchain search
    #: path; ``None`` degrades to the adapter's fallback contract.
    self._system_include_dirs = system_include_dirs
    self._adapter_for = {}
    self.mapping = {}

  def _adapter(self, language):
    """Resolve (and cache) the adapter owning one language tag."""
    adapter = self._adapter_for.get(language)
    if adapter is None:
      adapter = adapter_for_language(language)
      if adapter is None:
        raise ValueError(f"No adapter registered for language {language!r}")
      self._adapter_for[language] = adapter
    return adapter

  def classify(self, raw_import, language, local_modules):
    """Classify one raw import string; verdicts cached per run."""
    cache_key = f"{language}:{raw_import}"
    if cache_key not in self.mapping:
      adapter = self._adapter(language)
      self.mapping[cache_key] = self._resolve(adapter, raw_import, local_modules)
    return self.mapping[cache_key]

  def _resolve(self, adapter, raw_import, local_modules):
    """Shared ladder over adapter-declared root candidates.

    Data formats:
      * ``raw_import`` — the verbatim import string as written in source,
        e.g. ``"pandas"``, ``"numpy.linalg"``, ``"<vector>"``,
        ``'"my_module"'``, ``"my_package.submodule"``.
      * ``roots`` — list of candidate root strings extracted by the
        language adapter from ``raw_import``, e.g. ``["pandas"]``,
        ``["numpy"]``, ``["my_package"]``.
      * ``local_modules`` — set of module names that exist inside the
        package being indexed (e.g. ``{"core", "utils", "models"}``).
      * Return value — a ``(verdict, target)`` tuple where ``verdict``
        is one of ``IMPORT_INTERNAL``, ``IMPORT_KNOWN``,
        ``IMPORT_EXTERNAL``, ``IMPORT_EXTERNAL_UNRESOLVABLE`` and
        ``target`` is either ``None`` or a string like
        ``"package:absl-py"`` for internal-already-indexed packages.
    """
    roots = adapter.import_roots(raw_import)
    if not roots:
      # Extension-less bracket includes with no path are language
      # headers (``<vector>``): KNOWN by definition.
      return (IMPORT_KNOWN, None)
    for root in roots:
      verdict, target = self._match(adapter, root, local_modules, raw_import)
      if verdict != IMPORT_EXTERNAL:
        return verdict, target
    if adapter.is_builtin_import(raw_import, roots, self._system_include_dirs):
      # Case 2 of the three-case include rule: a bracket include whose
      # target exists under a real system include dir is a SYSTEM
      # include of a globally known package — the LLM knows it; no
      # indexing, no websearch. With no probed toolchain the adapter's
      # fallback covers compiler-internal names (``bits/`` etc.).
      return (IMPORT_KNOWN, None)
    return (IMPORT_EXTERNAL, raw_import)

  def _match(self, adapter, root, local_modules, raw_import):
    """Ladder shared by all languages: local, indexed, registry."""
    normalized = adapter.normalize_root(root)
    if root in local_modules or normalized in local_modules:
      return (IMPORT_INTERNAL, None)
    indexed = self._index.get(normalized)
    if indexed is not None:
      return (IMPORT_INTERNAL, f"package:{indexed}")
    if KnownEcosystemRegistry.classify(root) is EcosystemClassification.KNOWN:
      return (IMPORT_KNOWN, None)
    return (IMPORT_EXTERNAL, raw_import)
