"""Deterministic provider discovery for unresolvable externals (Part B).

Stage 1: the consumer's own manifests declare the dependency
(`ManifestInfo.declared_dependencies`, scanned by `source_loader`).
Stage 2: deterministic index existence probes (`apt-cache show`,
pip index) — never websearch/LLM guessing (that's stage 3, phase 2).

Discovery *proposes* ``{"method", "name", "url"?}`` providers; the
`EnvInstaller` executes them under the configured `install_policy`:

* ``never``  — no proposals, no installs (today's behavior).
* ``manual`` — proposals install only when the operator named the
  provider in ``environment.providers``.
* ``auto``   — proposals install as discovered.

Nothing here executes shell text: proposals are closed-schema dicts
validated by the installer before any argv is built.
"""

import logging
import shutil
import subprocess

from ai_librarian.indexer.env_install import is_valid_provider_name
from ai_librarian.indexer.import_gate import IMPORT_EXTERNAL_UNRESOLVABLE
from ai_librarian.indexer.lanes import split_verdict_key

# Importing the adapter modules performs their `register_adapter`
# side effect; root extraction below dispatches through the registry
# and stays empty without this (same pattern as pipeline.py).
from ai_librarian.parsing import (
    cpp_adapter,  # noqa: F401
    python_adapter,  # noqa: F401
)
from ai_librarian.parsing.base import adapter_for_language

_LOG = logging.getLogger(__name__)


def declared_names(manifests):
  """Normalized declared-dependency names from scanned manifests."""
  names = []
  for manifest in manifests or ():
    for dep in getattr(manifest, "declared_dependencies", ()) or ():
      if dep and dep not in names:
        names.append(dep)
  return names


def declared_repositories(manifests):
  """Stage-1 ``{name: url}`` repository declarations (first wins).

  Manifests without the mapping (every reader except CMake today)
  contribute nothing, so name-only ecosystems keep today's behavior.
  """
  repositories = {}
  for manifest in manifests or ():
    for dep_name, url in (getattr(manifest, "declared_repositories", None) or
                          {}).items():
      if dep_name and url and dep_name not in repositories:
        repositories[dep_name] = url
  return repositories


def propose(root, declared, exists_fn=None, repositories=None):
  """Deterministic proposal for one unresolvable root, or None.

  Stage 1: a declared dependency matching the root (case-insensitive
  exact, or the declared name is the root's first segment) makes the
  root a *named* candidate — checked by stage 2 probes. A declared
  repository URL for that exact name (`repositories`, from
  `FetchContent_Declare` today) short-circuits the probes: the
  manifest itself states where the dependency lives, so the proposal
  is a git clone of that URL under the declared name.
  Stage 2: `exists_fn(method, name) -> bool` probes index existence;
  `deb` is probed before `wheel` for C++-shaped names (hyphens,
  ``-dev`` suffixes) and `wheel` first otherwise. `exists_fn` is
  injectable for tests; the default probes apt-cache/pip presence
  through the installer's own tool checks.
  """
  if not is_valid_provider_name(root):
    return None
  if repositories:
    lowered_root = root.lower()
    for dep_name, url in repositories.items():
      if dep_name.lower() == lowered_root and url:
        return {"method": "git", "name": dep_name, "url": url, "declared": True}
  declared_hit = None
  lowered = root.lower()
  for dep in declared or ():
    dep_lower = dep.lower()
    if (dep_lower == lowered or dep_lower.split("/")[0] == lowered or
        _deb_name_matches(dep_lower, lowered)):
      declared_hit = dep
      break
  name = declared_hit or root
  if exists_fn is None:
    exists_fn = _default_exists
  for method in _method_order(name):
    try:
      found = exists_fn(method, name)
    except Exception:  # a probe failure degrades to the next method
      _LOG.debug("Environment discovery: %s probe for %r raised", method, name)
      found = False
    if found:
      return {
          "method": method,
          "name": name,
          "url": None,
          "declared": declared_hit is not None
      }
  return None


def _deb_name_matches(declared_lower, root_lower):
  """Debian library-package conventions for the include root.

  ``libfmt-dev`` provides ``<fmt/...>``; ``fmt`` the package provides
  root ``fmt`` directly. Both directions are checked without
  inventing names: the declared string must reduce to the root by
  stripping a ``lib`` prefix and/or a ``-dev`` suffix.
  """
  candidate = declared_lower
  if candidate.startswith("lib"):
    candidate = candidate[3:]
  if candidate.endswith("-dev"):
    candidate = candidate[:-4]
  return candidate == root_lower


def _method_order(name):
  if name.endswith("-dev") or "-" in name or "+" in name:
    return ("deb", "wheel", "rpm")
  return ("wheel", "deb", "rpm")


def _default_exists(method, name):
  """Index existence probe via the same tools the installer uses."""
  if method == "deb":
    if shutil.which("apt-cache") is None:
      return False
    proc = subprocess.run(["apt-cache", "show", name],
                          shell=False,
                          capture_output=True,
                          text=True,
                          timeout=30)
    return proc.returncode == 0
  if method == "wheel":
    return shutil.which("pip3") is not None or shutil.which("pip") is not None
  return False


def acquire_unresolvable(verdicts,
                         manifests,
                         installer,
                         policy,
                         operator_providers=(),
                         exists_fn=None):
  """Propose + (policy permitting) install providers for one package.

  Args:
    verdicts: persisted import verdicts (exported verdict key ->
      verdict value whose first element is the verdict kind), as
      `_discover_externals` reads them. Keys carry their language
      tag (``cpp:dcpl/threadpool.h``); the tag is stripped here
      before root extraction, per the boundary rule in `lanes.py`.
    manifests: the consumer's scanned ManifestInfo tuple.
    installer: EnvInstaller (or None when the env is disabled).
    policy: "never" | "manual" | "auto".
    operator_providers: provider dicts the operator named in config
      (`environment.providers`); only these install under "manual".
    exists_fn: stage-2 probe override (tests).

  Returns the list of installed manifest entries (possibly empty).
  """
  if installer is None or policy == "never":
    return []
  declared = declared_names(manifests)
  repositories = declared_repositories(manifests)
  operator_names = {
      p.get("name") for p in operator_providers or () if isinstance(p, dict)
  }
  installed = []
  seen_roots = set()
  for raw in sorted(verdicts or {}):
    verdict = (verdicts.get(raw) or (None,))[0]
    if verdict != IMPORT_EXTERNAL_UNRESOLVABLE:
      continue
    # Exported keys carry their language tag; root extraction is
    # language grammar, so it dispatches through the adapter — the
    # first candidate root is the anchoring package name.
    language, bare_raw = split_verdict_key(raw)
    adapter_cls = adapter_for_language(language)
    if adapter_cls is None:
      continue
    candidates = adapter_cls.import_roots(bare_raw)
    root = candidates[0] if candidates else ""
    if not root or root in seen_roots:
      continue
    seen_roots.add(root)
    proposal = propose(root, declared, exists_fn=exists_fn, repositories=repositories)
    if proposal is None:
      continue
    if policy == "manual" and proposal["name"] not in operator_names:
      _LOG.info(
          "Environment discovery: %s proposed for %r (manual: not named, "
          "skipping install)", proposal, root)
      continue
    entry = installer.ensure({
        "method": proposal["method"],
        "name": proposal["name"],
        "url": proposal.get("url")
    })
    if entry is not None:
      installed.append(entry)
      _LOG.info("Environment discovery: installed %s provider %r for %r",
                entry.get("method"), entry.get("name"), root)
  return installed
