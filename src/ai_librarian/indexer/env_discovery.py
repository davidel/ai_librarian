"""Provider discovery for unresolvable externals.

Deterministic lookup first: the consumer's own manifests declare the
dependency (`ManifestInfo.declared_dependencies`, scanned by
`source_loader`), then deterministic index existence probes
(`apt-cache show`, pip index). When neither names a provider, an
optional web finder may search the web and extract a provider spec
from the results — naming evidence only, re-validated before use.

Discovery *proposes* ``{"method", "name", "url"?}`` providers; the
`EnvInstaller` executes them under the configured `install_policy`:

* ``never``  — no proposals, no installs (today's behavior).
* ``manual`` — proposals install only when the operator named the
  provider in ``environment.providers``.
* ``auto``   — proposals install as discovered (web finder included,
  when one is configured).

Nothing here executes shell text: proposals are closed-schema dicts
validated by the installer before any argv is built.
"""

import logging
import shutil
import subprocess

from ai_librarian.indexer.env_install import (
    BUILD_METHODS,
    ENV_METHODS,
    _url_allowed,
    is_valid_provider_name,
)
from ai_librarian.indexer.import_gate import IMPORT_EXTERNAL_UNRESOLVABLE
from ai_librarian.indexer.lanes import verdict_root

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
  """Declared ``{name: url}`` repository declarations (first wins).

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


_PROVIDER_SPEC_KEYS = frozenset(("method", "name", "url"))


def validate_provider_spec(raw):
  """`chat_json` validator for a web-extracted provider spec.

  Closed schema only: exactly ``method``/``name``/``url``, a method
  from the installer's closed enum, a bare provider identifier, and
  (for git/cmake) an allowed clone URL. Anything else — extra keys
  such as commands, unknown methods, shell-shaped names, disallowed
  hosts — is rejected so the gateway retries, then the finder degrades.
  """
  if not isinstance(raw, dict):
    return "response must be a JSON object"
  if frozenset(raw) != _PROVIDER_SPEC_KEYS:
    return ("response must carry exactly method, name and url; got "
            f"{sorted(raw)}")
  method = raw.get("method")
  if method not in ENV_METHODS:
    return f"method must be one of {list(ENV_METHODS)}; got {method!r}"
  name = raw.get("name")
  if not is_valid_provider_name(name):
    return f"name must be a bare provider identifier; got {name!r}"
  url = raw.get("url")
  if method in ("git", "cmake"):
    if not _url_allowed(url):
      return f"url must be an allowed clone URL; got {url!r}"
  elif url is not None:
    return "url must be null unless method is git or cmake"
  return None


def make_web_finder(gateway,
                    web_searcher,
                    fetch_url_fn,
                    max_results=5,
                    max_fetches=2,
                    fetch_max_chars=4000):
  """Build a web-backed provider finder.

  The finder searches for installation evidence for one unresolved
  root, fetches the top hits through the caller's guarded fetcher,
  and asks the gateway to extract a closed provider spec. Every
  failure — no searcher, no hits, gateway error, invalid spec —
  degrades to ``None``; nothing here executes text from the web.
  """

  def find_provider(root, language=""):
    if gateway is None or web_searcher is None:
      return None
    lang = language or "unknown"
    query = f"how to install {lang} package {root}"
    try:
      results = web_searcher.search(query, max_results=max_results)
    except Exception:  # a search failure degrades to no evidence
      _LOG.debug("Provider web search for %r raised", root)
      return None
    if not results:
      return None
    sections = []
    for item in results:
      title = (item.get("title") or "").strip()
      url = (item.get("url") or "").strip()
      snippet = (item.get("snippet") or "").strip()
      if title or snippet:
        sections.append(f"Result: {title}\nURL: {url}\n{snippet}")
    fetched = 0
    if fetch_url_fn is not None:
      for item in results:
        if fetched >= max_fetches:
          break
        url = (item.get("url") or "").strip()
        if not url:
          continue
        try:
          text = fetch_url_fn(url)
        except Exception:  # an unfetchable hit contributes nothing
          continue
        text = (text or "").strip()[:fetch_max_chars]
        if text:
          sections.append(f"Page {url}:\n{text}")
          fetched += 1
    if not sections:
      return None
    from ai_librarian.llm import prompts
    from ai_librarian.llm.gateway import GatewayError

    try:
      spec = gateway.chat_json(prompts.PROVIDER_SPEC_PROMPT.format(
          root=root, language=lang, evidence="\n\n".join(sections)),
                               system=prompts.PROVIDER_SPEC_SYSTEM,
                               validate=validate_provider_spec)
    except GatewayError as error:
      _LOG.warning("Provider web finder: extraction failed for %r (%s)", root, error)
      return None
    if validate_provider_spec(spec) is not None:
      return None
    return {
        "method": spec["method"],
        "name": spec["name"],
        "url": spec.get("url"),
    }

  return find_provider


def propose(root,
            declared,
            exists_fn=None,
            repositories=None,
            web_finder_fn=None,
            language=""):
  """Proposal for one unresolvable root, or None.

  A declared dependency matching the root (case-insensitive exact,
  or the declared name is the root's first segment) makes the root a
  *named* candidate — checked by index existence probes. A declared
  repository URL for that exact name (`repositories`, from
  `FetchContent_Declare` today) short-circuits the probes: the
  manifest itself states where the dependency lives, so the proposal
  is a git clone of that URL under the declared name. When neither
  names a provider, `web_finder_fn(root, language)` may supply one
  from web evidence; its result is re-validated here before use.

  `exists_fn(method, name) -> bool` probes index existence; `deb` is
  probed before `wheel` for C++-shaped names (hyphens, ``-dev``
  suffixes) and `wheel` first otherwise. `exists_fn` is injectable
  for tests; the default probes apt-cache/pip presence through the
  installer's own tool checks.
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
  if web_finder_fn is not None:
    try:
      spec = web_finder_fn(root, language)
    except Exception:  # a finder failure degrades to no proposal
      _LOG.debug("Provider web finder for %r raised", root)
      spec = None
    if spec is not None and validate_provider_spec(spec) is None:
      if spec["method"] in ("git", "cmake"):
        return {
            "method": spec["method"],
            "name": spec["name"],
            "url": spec["url"],
            "declared": False,
        }
      try:
        verified = exists_fn(spec["method"], spec["name"])
      except Exception:
        verified = False
      if verified:
        return {
            "method": spec["method"],
            "name": spec["name"],
            "url": None,
            "declared": False,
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
                         exists_fn=None,
                         web_finder_fn=None,
                         build_policy="never"):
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
    exists_fn: index-existence probe override (tests).
    web_finder_fn: web-backed finder ``(root, language) -> spec|None``;
      consulted only under "auto" policy.
    build_policy: "never" | "manual" | "auto" for build-based
      methods (see `env_install.BUILD_METHODS`); build proposals are
      skipped unless permitted here. The installer enforces the same
      gate; this check keeps the skip (and its log line) local.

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
    # Exported keys carry their language tag; lanes owns the
    # tag-strip + adapter root extraction.
    _language, root = verdict_root(raw)
    if not root or root in seen_roots:
      continue
    seen_roots.add(root)
    proposal = propose(root,
                       declared,
                       exists_fn=exists_fn,
                       repositories=repositories,
                       web_finder_fn=web_finder_fn if policy == "auto" else None,
                       language=_language or "")
    if proposal is None:
      continue
    if policy == "manual" and proposal["name"] not in operator_names:
      _LOG.info(
          "Environment discovery: %s proposed for %r (manual: not named, "
          "skipping install)", proposal, root)
      continue
    if proposal["method"] in BUILD_METHODS and build_policy != "auto":
      _LOG.info(
          "Environment discovery: %s proposed for %r (build method "
          "requires build_policy=auto, skipping install)", proposal, root)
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
