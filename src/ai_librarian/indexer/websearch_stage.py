"""The websearch stage: describe unresolvable externals from the web.

Owns the per-API search -> fetch -> LLM-summarize cycle with its
global TTL cache and the run-wide search budget, plus the ``chat_json``
validator for per-API summaries. Lane routing lives in `lanes.py`,
shared with the gate and summarize stages; this module owns only the
side effects.

Lane keys are language-tagged like the gate's verdict map: a bare
import root for Python, ``cpp:{root}`` for C++ includes.

Every collaborator arrives through the constructor and the per-run
state arrives as a ``run()`` argument, so nothing here reaches into
the pipeline: a wiring mistake is a TypeError at construction time
rather than an AttributeError mid-run.

Public surface:
  WebSearchStage         — entry ``run(state)``; persists findings
  api_cache_key          — global per-API cache key
  now                    — epoch seconds for cache ``ts`` fields
  validate_api_summary   — chat_json validator for per-API summaries
"""

import logging
import time

from ai_librarian.indexer.lanes import lane_language
from ai_librarian.llm import prompts
from ai_librarian.llm.gateway import GatewayError, RateLimiter
from ai_librarian.parsing.language_registry import adapter_for_language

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


class WebSearchStage:
  """Stateful websearch lane for one package index run.

  Owns the per-API search -> fetch -> summarize cycle, its global TTL
  cache and the run-wide search budget. Every failure degrades to a
  warned skip — the lane never fails a run.

  Args:
    package: the package record being indexed.
    store: index store (findings and per-API cache records live here).
    gateway: LLM gateway for the per-API documentation summaries.
    websearch_config: resolved websearch policy dict, or None.
    web_searcher: search backend, or None (lane then skips).
    fetch_url_fn: URL fetch callable, or None.
  """

  def __init__(self,
               package,
               store,
               gateway,
               websearch_config=None,
               web_searcher=None,
               fetch_url_fn=None):
    self._package = package
    self._store = store
    self._gateway = gateway
    self._websearch_config = websearch_config
    self._web_searcher = web_searcher
    self._fetch_url_fn = fetch_url_fn
    #: The search budget is stage-owned config, so the limiter is built
    #: here instead of being carried through RunState.
    rpm = (websearch_config or {}).get("requests_per_minute")
    self._rate_limiter = RateLimiter(rpm) if rpm is not None else None

  def run(self, state):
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
    # Seed the side record's bare-root digests so an expired per-API
    # record can never resurrect through the per-package snapshot.
    state.websearch.websearch_findings = {
        key: digest for key, digest in (self._store.get(
            "symbol", self._store.websearch_findings_key(self._package.package_id)) or
                                        {}).items() if "|" not in key
    }
    for root, lane in state.gate.websearch_lanes.items():
      if lane != "websearch":
        continue
      apis = state.gate.usage.get(root, {}).get("apis", [])
      if not apis:
        # Zero-API fallback (evidence-free roots): today's root-level
        # search + per-package digest, no LLM summary — the excerpt
        # describes a root, not one API.
        if root in state.websearch.websearch_findings:
          _LOG.info("Websearch lane reusing cached findings for %s", root)
          continue
        # The lane key's language prefix routes the query template to
        # the owning adapter (bare root for Python, "cpp:"-prefixed
        # include root for C++)
        adapter = adapter_for_language(lane_language(root))
        query = adapter.search_query(root, apis)
        digest = self._web_search_call(state, root, query, apis)
        if digest is None:
          continue
        state.websearch.websearch_findings[root] = digest
        _LOG.info("Websearch lane documented %s (root-level)", root)
        continue
      # Per-API lane: cache first, then budget, then search+summarize.
      max_apis = min((self._websearch_config or {}).get("max_unknown_apis", 8),
                     (self._websearch_config or {}).get("max_searches_per_root", 5))
      adapter = adapter_for_language(lane_language(root))
      for api_name in apis[:max_apis]:
        digest = self._cached_api_digest(root, api_name)
        if digest is not None:
          state.websearch.websearch_findings[f"{root}|{api_name}"] = digest
          state.websearch.websearch_cache_hits += 1
          continue
        if not self._ensure_search_budget(state, root, api_name):
          continue
        state.websearch.searches_this_run += 1
        query = adapter.search_api_query(root, api_name)
        digest = self._search_fetch_summarize(state, root, api_name, query)
        if digest is None:
          continue  # LLM failure (or no searcher): nothing to show
        state.websearch.websearch_findings[f"{root}|{api_name}"] = digest
    self._store.set("symbol",
                    self._store.websearch_findings_key(self._package.package_id),
                    state.websearch.websearch_findings)

  def _cached_api_digest(self, root, api_name):
    """TTL-aware read of the global per-API record; None on miss/expiry.

    A fresh digest *or* a fresh not-found marker is returned (the
    caller treats both as "skip the search"); an expired record is
    deleted and reported as a miss. ``cache_ttl_s`` 0 = never expire.
    """
    key = api_cache_key(root, api_name)
    record = self._store.get("symbol", key)
    if record is None:
      return None
    ttl = (self._websearch_config or {}).get("cache_ttl_s", 0)
    if ttl > 0 and (now() - record.get("ts", 0)) > ttl:
      self._store.delete("symbol", key)
      _LOG.info("websearch lane: cache expired for %s", key)
      return None
    return record

  def _search_fetch_summarize(self, state, root, api_name, query):
    """One per-API websearch cycle; digest or None (nothing kept).

    Degradation contract (the lane never fails a run): no searcher
    configured, search error, or LLM summary failure returns None with
    a warning. Empty results persist a TTL-bearing not-found marker
    (skips re-searching an API with genuinely no docs) and return the
    marker digest; fetch failure degrades to an excerpt-less digest;
    a GatewayError or empty summary persists nothing so "summary
    present" always means "LLM verified".
    """
    if self._web_searcher is None or self._fetch_url_fn is None:
      _LOG.warning("Websearch lane has no searcher configured; skipping %s", root)
      return None
    if self._rate_limiter is not None:
      self._rate_limiter.acquire()
    state.websearch.websearch_calls += 1
    try:
      results = self._web_searcher.search(query, max_results=5)
    except Exception as error:
      _LOG.warning("Websearch lane search failed for %s (%s): %s", root, api_name,
                   error)
      return None
    if not results:
      _LOG.info("websearch lane: no results for %s (%s) — not-found marker", api_name,
                root)
      state.websearch.websearch_not_found += 1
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
      self._store.set("symbol", api_cache_key(root, api_name), marker)
      return marker
    top = results[0]
    url = top.get("url") or ""
    excerpt = ""
    if url:
      try:
        excerpt = (self._fetch_url_fn(url) or "")[:self._fetch_max_chars()]
      except Exception as error:
        _LOG.warning("Websearch lane fetch failed for %s (%s): %s", root, url, error)
    summary = self._summarize_external_api(api_name, root, excerpt)
    if not summary:
      # Decision: don't persist on LLM failure — a failed summary next
      # to a fresh excerpt would present a stale-looking summary as
      # authoritative. The next run re-searches and re-summarizes.
      return None
    state.websearch.websearch_summaries += 1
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
    self._store.set("symbol", api_cache_key(root, api_name), digest)
    return digest

  def _summarize_external_api(self, api_name, root, excerpt):
    """LLM summary of one external API's fetched docs; '' on failure."""
    try:
      raw = self._gateway.chat_json(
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

  def _web_search_call(self, state, root, query, apis):
    """One root-level search + top-hit fetch; returns the digest or None.

    Zero-API fallback path (evidence-free roots). Degradation contract:
    any failure (no searcher configured, search error, empty results,
    fetch error) logs a warning and returns None — the run proceeds
    with lower-confidence summaries.
    """
    if self._web_searcher is None or self._fetch_url_fn is None:
      _LOG.warning("Websearch lane has no searcher configured; skipping %s", root)
      return None
    state.websearch.websearch_calls += 1
    try:
      results = self._web_searcher.search(query, max_results=5)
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
        excerpt = self._fetch_url_fn(url)[:2000]
      except Exception as error:
        _LOG.warning("Websearch lane fetch failed for %s (%s): %s", root, url, error)
    return {
        "query": query,
        "apis": apis,
        "title": top.get("title") or "",
        "url": url,
        "excerpt": excerpt,
    }

  def _ensure_search_budget(self, state, root, api_name):
    """Run-wide budget gate; True when the caller may search.

    Returns False (with a warned tally) once ``max_searches_per_package``
    fresh searches have been spent this run. Budget exhaustion is NOT a
    not-found outcome — no marker is persisted for skipped APIs, so the
    next run retries them.
    """
    cap = (self._websearch_config or {}).get("max_searches_per_package", 20)
    if state.websearch.searches_this_run < cap:
      return True
    _LOG.warning("websearch lane: search budget exhausted (%s) — skipping %s (%s)", cap,
                 root, api_name)
    state.websearch.websearch_budget_skipped += 1
    return False

  def _fetch_max_chars(self):
    """Per-API excerpt budget; the config's fetch cap (2000 fallback)."""
    return (self._websearch_config or {}).get("fetch_max_chars", 2000)
