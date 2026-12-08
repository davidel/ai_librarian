"""Per-run mutable state for the indexing pipeline.

One `RunState` instance is created by `IndexPipeline.run()` and handed
explicitly to each stage. Nothing here outlives a run; the pipeline
object itself stays safe to re-run (previously these fields lived on
the pipeline, so a second `run()` silently inherited the previous
run's tallies, findings, and caches).

Attribute groups (each documents the stage that owns it):
  * parse stage — file_texts, module_headers, parse_errors,
    resolve_events, flag_groups/flag_source/compile_db_fallbacks.
  * gate stage — usage, declared_roots_by_file, cpp_declared_edges,
    cpp_attributed_calls, websearch_lanes.
  * websearch stage — websearch_findings/lanes tallies, searches_this_run,
    search_rate_limiter.
  * summarize stage — summaries, graph_symbols, item-reverse-deps live on
    the ledger and graph objects instead where ownership is tighter.
"""

from __future__ import annotations

from ai_librarian.llm.gateway import RateLimiter


class RunState:
  """All per-run mutable state; created fresh by every `run()` call.

  Args:
    websearch_config: resolved websearch policy dict, or None. Only
      used to derive the optional rate limiter; the policy itself is
      consulted by the websearch stage through the pipeline config.
  """

  def __init__(self, websearch_config=None):
    #: rel path -> source text (parse stage), consumed by summarize
    #: prompt blocks and embedding composition.
    self.file_texts = {}
    #: rel path -> ModuleImports header (parse stage); rendered into
    #: the "Module context:" block by module_context_block().
    self.module_headers = {}
    #: rel path -> error string for files that failed to parse OR
    #: parsed to zero symbols (parse stage; run stats "parse_errors").
    self.parse_errors = {}
    #: rel path -> str: files whose adapter.parse raised (actual
    #: crashes; distinct from zero-symbol degradation). Run stats key
    #: "parse_exceptions".
    self.parse_exceptions = {}
    #: rel path -> str: files that parsed but produced no symbols.
    #: Run stats key "zero_symbol_files".
    self.zero_symbol_files = {}
    #: clang-session state: extracted resolution events (INTERNAL /
    #: EXTERNAL rung evidence for the gate), filled by the parse stage.
    self.resolve_events = []
    #: member id -> items consuming it as a dependency (cascade skip).
    #: If a dependency item defers, all items in its reverse-dep list
    #: are cascade-skipped with reason "cascade:<dep_member_id>".
    self.item_reverse_deps = {}
    #: symbol id -> the current summary string, the summarize stage's
    #: intra-run cache consulted before every prompt build.
    self.summaries = {}
    #: symbol id -> SymbolRecord for the run's graph nodes (parse +
    #: graph stage output; the summarize stage reads shapes from here).
    self.graph_symbols = {}
    #: compile_commands.json resolution, resolved once per run, lazily
    #: on first C++ parse.
    self.flag_groups = None
    self.flag_source = None
    #: compile-db → heuristic degradations, one `(reason, detail)` pair
    #: per contract ("every fallback records a tally event with the
    #: reason"); surfaced in the run stats for the CLI's failure tally.
    self.compile_db_fallbacks = []
    #: raw import census per root (gate stage), feeding api-summary
    #: context and the usage-driven prompt blocks.
    self.usage = {}
    # C++ declaration attribution (see the gate stage): lane root
    # per absolute declared-file realpath; empty for Python runs.
    self.declared_roots_by_file = {}
    self.cpp_declared_edges = 0
    self.cpp_attributed_calls = 0
    #: per-unresolvable-root lane decision, filled by the gate stage.
    self.websearch_lanes = {}
    #: findings keys -> digest, seeded from the persisted side record
    #: at run start and extended by the lane. Key shapes: a bare
    #: ``root`` for zero-API root-level digests, ``f"{root}|{api}"``
    #: for per-API digests (strings because the findings dict is
    #: JSON-serialized into stats and the side record). Per-API entries
    #: are re-read from the global TTL cache each run — only bare-root
    #: fallback digests are seeded into this dict from the side record
    #: (an expired per-API digest must not resurrect via the per-package
    #: record).
    self.websearch_findings = {}
    #: run tally input: websearch calls issued by the lane.
    self.websearch_calls = 0
    #: run-wide search budget counter (see _ensure_search_budget).
    self.searches_this_run = 0
    #: run tally counters for the per-API lane (additive in stats):
    self.websearch_cache_hits = 0
    self.websearch_summaries = 0
    self.websearch_not_found = 0
    self.websearch_budget_skipped = 0
    #: Optional websearch rate limiter (requests/minute) built from
    #: config; None = unlimited (acquire() is then never called).
    self.search_rate_limiter = None
    if websearch_config is not None and websearch_config.get(
        "requests_per_minute") is not None:
      self.search_rate_limiter = RateLimiter(websearch_config["requests_per_minute"])
