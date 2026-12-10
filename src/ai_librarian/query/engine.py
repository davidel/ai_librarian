"""`search_library`: hybrid code search over the index.

Pipeline: query rewrite (LLM, degradable to the raw query) -> hybrid
recall (FTS5 lexical + vec0 vector via the IndexStore seam) ->
Reciprocal Rank Fusion -> LLM rerank (degradable to fused order) ->
materialization into agent-lean dicts. Every LLM stage degrades
gracefully: a search must return results even when the query LLM is
down, which is why failures are logged as warnings instead of raised.
"""

import logging
import sqlite3

from ai_librarian.config.defaults import (
    QUERY_RECALL_LIMIT,
    QUERY_RERANK_POOL,
    QUERY_SEARCH_LIMIT,
)
from ai_librarian.llm import prompts
from ai_librarian.llm.gateway import GatewayError
from ai_librarian.models import validate_language

__all__ = ["SearchEngine"]

_LOG = logging.getLogger(__name__)

# Reciprocal Rank Fusion constant (Cormack et al. 2009): larger values
# dampen the influence of top ranks; 60 is the standard default.
_FUSION_K = 60

# Recall width: candidates fetched per channel before fusion. Wide
# enough that the reranker sees a competitive pool, narrow enough that
# LLM prompt cost stays bounded. Configured via [query].recall_limit.
# Candidates sent to the rerank prompt; the rest keep fused order —
# configured via [query].rerank_pool.
_REWRITE_SYSTEM = ("You rewrite code search queries for hybrid retrieval."
                   " STRICT raw JSON only.")

_REWRITE_FIELDS = ("lexical", "semantic")


def _validate_rewrite(raw):
  """Validator for `chat_json`: strict rewrite shape."""
  if not isinstance(raw, dict):
    return "the response must be a JSON object"
  missing = [f for f in _REWRITE_FIELDS if f not in raw]
  if missing:
    return f"missing fields: {missing}"
  for field in _REWRITE_FIELDS:
    if not isinstance(raw[field], str) or not raw[field].strip():
      return f"{field} must be a non-empty string"
  keywords = raw.get("keywords", [])
  if keywords is not None and (not isinstance(keywords, list) or
                               not all(isinstance(k, str) for k in keywords)):
    return "keywords must be a list of strings"
  return None


def _validate_rerank(ids):
  """Closure over the candidate ids: requires a permutation of them."""
  expected = set(ids)

  def validate(raw):
    if not isinstance(raw, dict):
      return "the response must be a JSON object"
    ranking = raw.get("ranking")
    if not isinstance(ranking, list) or not all(isinstance(i, str) for i in ranking):
      return "ranking must be a list of symbol_id strings"
    if len(ranking) != len(expected) or set(ranking) != expected:
      return ("ranking must be a permutation of the candidate ids:"
              f" {sorted(expected)}")
    return None

  return validate


def _reciprocal_rank_fusion(listings, k=_FUSION_K):
  """RRF over ranked id lists: `score(id) = sum(1 / (k + rank))`.

  Args:
    listings: iterable of (list of symbol_id) rankings, best first.
    k: damping constant.

  Returns:
    list of (symbol_id, score), best first. Ties break by first
    appearance across channels (stable ordering without LLM variance).
  """
  scores = {}
  first_seen = {}
  for listing in listings:
    for rank, symbol_id in enumerate(listing):
      scores[symbol_id] = scores.get(symbol_id, 0.0) + 1.0 / (k + rank + 1)
      first_seen.setdefault(symbol_id, (len(first_seen), rank))
  return sorted(scores.items(), key=lambda kv: (-kv[1], first_seen[kv[0]]))


def _make_result_dict(record, package_name):
  """Agent-lean hit: identity + summary, never source text."""
  return {
      "symbol_id": record.get("symbol_id"),
      "qualified_name": record.get("qualified_name"),
      "language": record.get("language"),
      "kind": record.get("kind"),
      "signature": record.get("signature"),
      "summary": record.get("summary"),
      "package_id": record.get("package_id"),
      "package_name": package_name,
  }


class SearchEngine:
  """Serving-side `search_library` over an IndexStore.

  One engine per query LLM profile; the store is shared with the
  indexer (KV + FTS5 + vec0 seam).

  The search pipeline is a 5-stage funnel. Each LLM stage degrades
  gracefully — a search must return results even when the query LLM
  is down, which is why failures are logged as warnings instead of
  raised:

    1. Query rewrite (LLM) -> lexical + semantic sub-queries + keywords
       On failure: raw query used on both channels.

    2. Hybrid recall (IndexStore seam)
       - FTS5 lexical search over symbol text (qualified_name, summary,
         keywords, parameters_desc)
       - vec0 vector search over embeddings (query LLM embedding)
       Each returns up to `fetch_k` (config: [query].recall_limit).

    3. Reciprocal Rank Fusion (RRF) over the two channel rankings
       Score(id) = sum(1 / (k + rank)) with k=60 (standard default).
       Ties break by first appearance across channels — deterministic
       without LLM variance.

    4. LLM rerank of the top `rerank_pool` fused candidates
       On failure: keep fused order. Pool smaller than `rerank_pool`
       keeps fused order.

    5. Materialization into agent-lean dicts
       Identity + summary only — never source text. Unknown symbol_ids
       are skipped. Result cap is `limit` (config: [query].search_limit).

  Why shared store: the indexer writes KV + FTS5 + vec0 rows in one
  SQLite transaction; the reader only reads. Both processes can have
  their own connection (WAL mode) without corruption.
  """

  def __init__(self,
               store,
               gateway=None,
               fetch_k=QUERY_RECALL_LIMIT,
               rerank_pool=QUERY_RERANK_POOL):
    self._store = store
    self._gateway = gateway
    self._fetch_k = fetch_k
    self._rerank_pool = rerank_pool

  def search(self,
             query,
             language,
             limit=QUERY_SEARCH_LIMIT,
             rewrite=True,
             rerank=True):
    """Run the full search pipeline; returns ranked result dicts.

    Language is mandatory: every query targets exactly one canonical
    language key, and every result belongs to that language.

    Args:
      query: natural-language query as the agent phrased it.
      language: one canonical tag from `models.LANGUAGE_TAGS`.
      limit: max results returned.
      rewrite: False skips the query LLM entirely (raw query on both
        channels).
      rerank: False keeps the fused order and skips the rerank call.

    Returns:
      list of dicts: symbol_id, qualified_name, language, kind,
      signature, summary, package_id, package_name.
    """
    validate_language(language)
    if not query or not query.strip():
      raise ValueError("Query must be a non-empty string")
    query = query.strip()
    if not self._store_has_packages():
      raise LookupError("The index is empty: run `ai-librarian index` first")
    lexical, semantic, keywords = self._rewrite(query, language, rewrite)
    # Channels return {"symbol_id", "score"} dicts; fusion only needs
    # the ranking, so the scores are dropped here.
    try:
      lexical_hits = [
          hit["symbol_id"]
          for hit in self._store.search_text(lexical, language, self._fetch_k)
      ]
    except sqlite3.Error as error:
      # A malformed FTS5 expression must never kill a search: degrade to
      # vector-only recall, mirroring the rewrite/rerank degradation.
      _LOG.warning("Lexical search failed (%s); vector channel only", error)
      lexical_hits = []
    semantic_hits = [
        hit["symbol_id"] for hit in self._search_semantic(semantic, language)
    ]
    fused = _reciprocal_rank_fusion([lexical_hits, semantic_hits])
    ordering = self._rerank(query, language, keywords, fused, rerank)
    return self._materialize(ordering, limit)

  def _store_has_packages(self):
    for _ in self._store.scan("package"):
      return True
    return False

  def _rewrite(self, query, language, enabled):
    """LLM rewrite, degrading to the raw query on any failure."""
    if not enabled or self._gateway is None:
      return query, query, []
    prompt = prompts.QUERY_REWRITE_PROMPT.format(query=query, language=language)
    try:
      raw = self._gateway.chat_json(
          prompt,
          system=_REWRITE_SYSTEM,
          validate=_validate_rewrite,
      )
    except GatewayError as error:
      _LOG.warning("Query rewrite failed (%s); using the raw query", error)
      return query, query, []
    return raw["lexical"], raw["semantic"], raw.get("keywords") or []

  def _search_semantic(self, text, language):
    """Vector channel; embeds via the query gateway when present."""
    if self._gateway is None:
      return []
    try:
      embedding = self._gateway.embed(text)
    except GatewayError as error:
      _LOG.warning("Embedding failed (%s); vector channel skipped", error)
      return []
    return self._store.search_vector(embedding, language, self._fetch_k)

  def _rerank(self, query, language, keywords, fused, enabled):
    """LLM rerank of the fused top pool, degrading to fused order."""
    if not enabled or self._gateway is None or len(fused) < 2:
      return [symbol_id for symbol_id, _ in fused]
    pool = [symbol_id for symbol_id, _ in fused[:self._rerank_pool]]
    summary_by_id = self._summaries_for(pool)
    missing = [sid for sid in pool if sid not in summary_by_id]
    if missing:
      _LOG.warning("Rerank pool incomplete (%d missing); using fused order",
                   len(missing))
      return [symbol_id for symbol_id, _ in fused]
    candidates = "\n".join(f"{sid}, {summary_by_id[sid]}" for sid in pool)
    prompt = prompts.RERANK_PROMPT.format(query=query,
                                          language=language,
                                          candidates=candidates)
    try:
      raw = self._gateway.chat_json(
          prompt,
          system=prompts.RERANK_SYSTEM,
          validate=_validate_rerank(pool),
      )
    except GatewayError as error:
      _LOG.warning("Rerank failed (%s); using fused order", error)
      return [symbol_id for symbol_id, _ in fused]
    return raw["ranking"] + [sid for sid, _ in fused if sid not in set(raw["ranking"])]

  def _summaries_for(self, pool):
    """Fetch stored summaries for the rerank prompt."""
    summaries = {}
    for sid in pool:
      record = self._store.get("symbol", sid)
      if record is not None:
        summaries[sid] = record.get("summary") or ""
    return summaries

  def _materialize(self, ordering, limit):
    """Resolve ids to agent-lean dicts; unknown ids are skipped."""
    results = []
    seen = set()
    for symbol_id in ordering:
      if symbol_id in seen:
        continue
      seen.add(symbol_id)
      record = self._store.get("symbol", symbol_id)
      if record is None:
        continue
      package = self._store.get("package", record.get("package_id"))
      results.append(_make_result_dict(record, (package or {}).get("name")))
      if len(results) >= limit:
        break
    return results
