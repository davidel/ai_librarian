"""Query serving: two-phase discovery over the index (Phase 4).

`engine.py` — `search_library`: query rewrite (LLM, degradable to the
raw query), hybrid recall (BM25 + vectors), Reciprocal Rank Fusion,
LLM rerank (degradable to fused order), and materialization into
agent-lean result dicts.

`fetcher.py` — `fetch_symbol_source`: source resolution by coordinates
(declared local roots, viewer URLs, depth-1 internal dependency
attachment).
"""

__all__ = ["fetcher", "engine"]
