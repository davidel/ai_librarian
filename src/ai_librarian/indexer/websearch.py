"""The websearch lane: describe unresolvable externals from the web.

Extracted from pipeline.py (step 8 of the refactor plan): the lane's
per-API search -> fetch -> LLM-summarize cycle with its global TTL
cache, the run-wide search budget, the pure lane-routing helpers, and
the ``chat_json`` validator for per-API summaries.

Design (approved plan): stages communicate via ``RunState`` + return
values; ``pipeline.py`` stays the sole owner of stage order. The pure
helpers take ``websearch_config`` / ``language`` explicitly instead of
reading pipeline wiring, so the gate stage keeps calling them without
a back-reference. The stateful cycle lives on ``WebSearchStage``, which
reads only the frozen pipeline wiring it needs (store, gateway, state,
websearch config, searcher, fetch hook) — the same ``p``-holding shape
as ParseStage / SummarizeStage.

Public surface:
  WebSearchStage(p)      — entry ``run()``; persists per-package findings
  api_cache_key          — global per-API cache key
  lane_root              — language-tagged lane key for a raw import
  lane_language          — inverse of lane_root
  lane_for_root          — lane for one unresolvable root
  local_modules          — top-level importable names inside a package
  websearch_policy       — resolved policy for the run
  now                    — epoch seconds for cache ``ts`` fields
  validate_api_summary   — chat_json validator for per-API summaries
"""

import logging
import time

from ai_librarian.indexer.import_gate import normalized_name
from ai_librarian.llm import prompts
from ai_librarian.llm.gateway import GatewayError
from ai_librarian.parsing.base import (
    adapter_for_language,
    get_adapter,
)

_LOG = logging.getLogger(__name__)


def now():
  """Epoch seconds for the per-API cache records' ``ts`` field."""
  return int(time.time())


def validate_api_summary(raw):
  """chat_json validator for the per-API summary response.

  Requires the JSON object to carry a non-empty string "summary" so a
  vacuous reply fails validation and triggers the gateway's corrective
  retry instead of persisting an empty summary.
  """
  if not isinstance(raw, dict):
    return "response must be a JSON object"
  if not isinstance(raw.get("summary"), str) or not raw.get("summary").strip():
    return "field 'summary' must be a non-empty string"
  return None


def api_cache_key(root, api_name):
  """Global per-API cache key: ``websearch:api:{root}:{api}``."""
  return f"websearch:api:{root}:{api_name}"


def lane_root(raw_import, language):
  """Language-tagged lane key for one unresolvable raw import.

  Delegates to the language's ``lane_key`` hook (bare dotted root
  for Python, ``"cpp:"-prefixed include root for C++); never empty
  for an unresolvable import: single-segment bracket includes carry
  no resolution anchor, so the gate cannot mark them
  EXTERNAL_UNRESOLVABLE in the first place.
  """
  adapter = adapter_for_language(language)
  return adapter.lane_key(raw_import)


def lane_language(root):
  """Inverse of `lane_root`: the language tag encoded in a lane key.

  The only lane-key *decoder* in the codebase: matches the ``"cpp:"``
  lane-key prefix convention declared by the C++ adapter's
  ``lane_key`` hook. Adding a language with a distinct lane-key
  prefix means extending this one mapping — every lane consumer
  (search, web context) keeps asking this hook.
  """
  if root.startswith("cpp:"):
    return "cpp"
  return "python"


def lane_for_root(websearch_config, root):
  """Websearch lane for one unresolvable import root.

  Every unresolvable root goes to the websearch lane; the per-API
  loop caps the searched APIs per root (``max_unknown_apis`` ∩
  ``max_searches_per_root``), so heavy roots get their top-N APIs
  described per-API instead of being queued for a full reindex
  (which would misdescribe a whole-package dependency and could not
  even see the APIs). Light usage needs no lane distinction at all.
  """
  del root  # symmetric signature with lane_root; config decides alone
  if websearch_config is None:
    return "fail"
  return "websearch"


def local_modules(parse_results, package):
  """Top-level importable names inside this package.

  Sibling files at the package root (``import mod_a``) and nested
  packages (``import sub.thing``) are intra-package wiring; the gate
  must never flag them EXTERNAL. Derived from the parse, so both
  whole-package layouts (``pkg/mod.py`` with ``import pkg.mod``) and
  flat root layouts (``mod.py`` with ``import mod``) resolve.
  """
  modules = set()
  adapter_by_language = {}
  for rel in parse_results:
    adapter_cls = get_adapter(rel)
    if adapter_cls is None:
      continue  # non-source extensions never contribute anchors
    language_hook = adapter_by_language.get(adapter_cls.LANGUAGE_NAME)
    if language_hook is None:
      language_hook = adapter_cls.local_module_names
      adapter_by_language[adapter_cls.LANGUAGE_NAME] = language_hook
    modules.update(language_hook(rel, package.name))
  # The package's own root name is importable from within it (a
  # sibling module may import ``<name>.other_module`` from a *flat*
  # layout where the workspace root IS the package).
  modules.add(package.name)
  modules.add(normalized_name(package.name))
  return modules


def websearch_policy(websearch_config):
  """Resolved policy for this run: config value, defaulting to never."""
  if websearch_config is None:
    return "never"
  return websearch_config["policy"]


class WebSearchStage:
  """Stateful websearch lane for one package index run.

  Holds the pipeline (``p``) and reads only the frozen wiring it
  needs: ``_store``, ``_gateway``, ``_state``, ``_websearch_config``,
  ``_web_searcher`` and ``_fetch_url_fn``. The pipeline owns stage
  order; this stage owns the per-API search -> fetch -> summarize
  cycle, its global TTL cache and the run-wide search budget. Every
  failure degrades to a warned skip — the lane never fails a run.
  """

  def __init__(self, p):
    self._p = p

  def run(self):
    """Describe unresolvable externals from the web (6.6).

    Lane keys are language-tagged like the gate's verdict map: a bare
    import root for Python, ``cpp:{root}`` for C++ includes. For every
    root in the lane:
    * roots with attributed APIs go per-API: one targeted search per
      used API (capped per root and per run), top hit fetched, docs
      LLM-summarized once into the global TTL cache
      (``websearch:api:{root}:{api}``) — later packages and runs hit
      the cache instead of re-searching and re-summarizing;
    * evidence-free roots keep the root-level search + per-package
      digest (no API to target), seeded from the side record on
      re-index.
    Every failure degrades to a warned skip — the lane never fails a
    run; network weather is not an indexing verdict.
    """
    for root, lane in self._p._state.websearch_lanes.items():
      if lane != "websearch":
        continue
      apis = self._p._state.usage.get(root, {}).get("apis", [])
      if not apis:
        # Zero-API fallback (evidence-free roots): today's root-level
        # search + per-package digest, no LLM summary — the excerpt
        # describes a root, not one API.
        if root in self._p._state.websearch_findings:
          _LOG.info("Websearch lane reusing cached findings for %s", root)
          continue
        # The lane key's language prefix routes the query template to
        # the owning adapter (bare root for Python, "cpp:"-prefixed
        # include root for C++)
        adapter = adapter_for_language(lane_language(root))
        query = adapter.search_query(root, apis)
        digest = self._web_search_call(root, query, apis)
        if digest is None:
          continue
        self._p._state.websearch_findings[root] = digest
        _LOG.info("Websearch lane documented %s (root-level)", root)
        continue
      # Per-API lane: cache first, then budget, then search+summarize.
      max_apis = min((self._p._websearch_config or {}).get("max_unknown_apis", 8),
                     (self._p._websearch_config or {}).get("max_searches_per_root", 5))
      adapter = adapter_for_language(lane_language(root))
      for api_name in apis[:max_apis]:
        digest = self._cached_api_digest(root, api_name)
        if digest is not None:
          self._p._state.websearch_findings[f"{root}|{api_name}"] = digest
          self._p._state.websearch_cache_hits += 1
          continue
        if not self._ensure_search_budget(root, api_name):
          continue
        self._p._state.searches_this_run += 1
        query = adapter.search_api_query(root, api_name)
        digest = self._search_fetch_summarize(root, api_name, query)
        if digest is None:
          continue  # LLM failure (or no searcher): nothing to show
        self._p._state.websearch_findings[f"{root}|{api_name}"] = digest
    self._p._store.set("symbol",
                       f"pkg:{self._p._package.package_id}:websearch_findings",
                       self._p._state.websearch_findings)

  def _cached_api_digest(self, root, api_name):
    """TTL-aware read of the global per-API record; None on miss/expiry.

    A fresh digest *or* a fresh not-found marker is returned (the
    caller treats both as "skip the search"); an expired record is
    deleted and reported as a miss. ``cache_ttl_s`` 0 = never expire.
    """
    key = api_cache_key(root, api_name)
    record = self._p._store.get("symbol", key)
    if record is None:
      return None
    ttl = (self._p._websearch_config or {}).get("cache_ttl_s", 0)
    if ttl > 0 and (now() - record.get("ts", 0)) > ttl:
      self._p._store.delete("symbol", key)
      _LOG.info("websearch lane: cache expired for %s", key)
      return None
    return record

  def _search_fetch_summarize(self, root, api_name, query):
    """One per-API websearch cycle; digest or None (nothing kept).

    Degradation contract (the lane never fails a run): no searcher
    configured, search error, or LLM summary failure returns None with
    a warning. Empty results persist a TTL-bearing not-found marker
    (skips re-searching an API with genuinely no docs) and return the
    marker digest; fetch failure degrades to an excerpt-less digest;
    a GatewayError or empty summary persists nothing so "summary
    present" always means "LLM verified".
    """
    if self._p._web_searcher is None or self._p._fetch_url_fn is None:
      _LOG.warning("Websearch lane has no searcher configured; skipping %s", root)
      return None
    if self._p._state.search_rate_limiter is not None:
      self._p._state.search_rate_limiter.acquire()
    self._p._state.websearch_calls += 1
    try:
      results = self._p._web_searcher.search(query, max_results=5)
    except Exception as error:
      _LOG.warning("Websearch lane search failed for %s (%s): %s", root, api_name,
                   error)
      return None
    if not results:
      _LOG.info("websearch lane: no results for %s (%s) — not-found marker", api_name,
                root)
      self._p._state.websearch_not_found += 1
      marker = {
          "query": query,
          "title": "",
          "url": "",
          "excerpt": "",
          "summary": "",
          "api_name": api_name,
          "root": root,
          "ts": now(),
      }
      self._p._store.set("symbol", api_cache_key(root, api_name), marker)
      return marker
    top = results[0]
    url = top.get("url") or ""
    excerpt = ""
    if url:
      try:
        excerpt = (self._p._fetch_url_fn(url) or "")[:self._fetch_max_chars()]
      except Exception as error:
        _LOG.warning("Websearch lane fetch failed for %s (%s): %s", root, url, error)
    summary = self._summarize_external_api(api_name, root, excerpt)
    if not summary:
      # Decision: don't persist on LLM failure — a failed summary next
      # to a fresh excerpt would present a stale-looking summary as
      # authoritative. The next run re-searches and re-summarizes.
      return None
    self._p._state.websearch_summaries += 1
    digest = {
        "query": query,
        "title": top.get("title") or "",
        "url": url,
        "excerpt": excerpt,
        "summary": summary,
        "api_name": api_name,
        "root": root,
        "ts": now(),
    }
    self._p._store.set("symbol", api_cache_key(root, api_name), digest)
    return digest

  def _summarize_external_api(self, api_name, root, excerpt):
    """LLM summary of one external API's fetched docs; '' on failure."""
    try:
      raw = self._p._gateway.chat_json(
          system=prompts.EXTERNAL_API_SUMMARY_SYSTEM,
          prompt=prompts.EXTERNAL_API_SUMMARY_PROMPT.format(api_name=api_name,
                                                            root=root,
                                                            excerpt=excerpt or
                                                            "(no docs found)",
                                                            api_summary_budget=200),
          validate=validate_api_summary,
      )
    except GatewayError as error:
      _LOG.warning("websearch lane: API summary failed for %s (%s): %s", api_name, root,
                   error)
      return ""
    return (raw.get("summary") or "").strip()

  def _web_search_call(self, root, query, apis):
    """One root-level search + top-hit fetch; returns the digest or None.

    Zero-API fallback path (evidence-free roots). Degradation contract:
    any failure (no searcher configured, search error, empty results,
    fetch error) logs a warning and returns None — the run proceeds
    with lower-confidence summaries.
    """
    if self._p._web_searcher is None or self._p._fetch_url_fn is None:
      _LOG.warning("Websearch lane has no searcher configured; skipping %s", root)
      return None
    self._p._state.websearch_calls += 1
    try:
      results = self._p._web_searcher.search(query, max_results=5)
    except Exception as error:
      _LOG.warning("Websearch lane search failed for %s: %s", root, error)
      return None
    if not results:
      _LOG.warning("Websearch lane found no results for %s", root)
      return None
    top = results[0]
    url = top.get("url") or ""
    excerpt = ""
    if url:
      try:
        excerpt = self._p._fetch_url_fn(url)[:2000]
      except Exception as error:
        _LOG.warning("Websearch lane fetch failed for %s (%s): %s", root, url, error)
    return {
        "query": query,
        "apis": apis,
        "title": top.get("title") or "",
        "url": url,
        "excerpt": excerpt,
    }

  def _ensure_search_budget(self, root, api_name):
    """Run-wide budget gate; True when the caller may search.

    Returns False (with a warned tally) once ``max_searches_per_package``
    fresh searches have been spent this run. Budget exhaustion is NOT a
    not-found outcome — no marker is persisted for skipped APIs, so the
    next run retries them.
    """
    cap = (self._p._websearch_config or {}).get("max_searches_per_package", 20)
    if self._p._state.searches_this_run < cap:
      return True
    _LOG.warning("websearch lane: search budget exhausted (%s) — skipping %s (%s)", cap,
                 root, api_name)
    self._p._state.websearch_budget_skipped += 1
    return False

  def _fetch_max_chars(self):
    """Per-API excerpt budget; the config's fetch cap (2000 fallback)."""
    return (self._p._websearch_config or {}).get("fetch_max_chars", 2000)
