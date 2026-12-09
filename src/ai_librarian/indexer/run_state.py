"""Per-run mutable state for the indexing pipeline.

One `RunState` instance is created by `IndexPipeline.run()` and handed
explicitly to each stage as a `run()` argument — never stored on a
stage, so nothing here outlives a run and the pipeline object stays
safe to re-run.

Attribute groups (each documents the stage that fills it):
  * parse stage — file_texts, module_headers, system_include_dirs,
    parse_errors/exceptions, zero_symbol_files, resolve_events,
    flag_groups/flag_source/compile_db_fallbacks.
  * gate stage — usage, declared_roots_by_file, cpp_declared_edges,
    cpp_attributed_calls, websearch_lanes.
  * websearch stage — websearch_findings, websearch_calls,
    websearch_cache_hits/summaries/not_found/budget_skipped,
    searches_this_run.
  * summarize stage — graph_symbols, summaries, item_reverse_deps.

Deliberately free of collaborator imports: a state bag must not depend
on the LLM layer, so the websearch rate limiter is built by the stage
that uses it, not here.
"""


class RunState:
  """All per-run mutable state; created fresh by every `run()` call."""

  def __init__(self):
    #: rel path -> source text (parse stage), consumed by summarize
    #: prompt blocks and embedding composition.
    self.file_texts = {}
    #: rel path -> ModuleImports header (parse stage); rendered into
    #: the "Module context:" block by module_context_block().
    self.module_headers = {}
    #: Case-2 system include dirs probed from the clang session, or
    #: None (parse stage). Published as a value so the gate reads it
    #: without holding a live parse stage.
    self.system_include_dirs = None
    #: rel path -> error string for files that failed to parse OR
    #: parsed to zero symbols (parse stage; run stats "parse_errors").
    self.parse_errors = {}
    #: rel path -> exception text, i.e. parse_errors minus the
    #: zero-symbol entries (parse stage; run stats).
    self.parse_exceptions = {}
    #: rel path -> error string for files that parsed but yielded no
    #: symbols (parse stage; run stats).
    self.zero_symbol_files = {}
    #: Clang-session resolution events (inline / spell-root matched /
    #: unresolved). The gate joins them with the C++ spelling roots.
    self.resolve_events = []
    #: compile_commands.json flag groups per source root (parse stage),
    #: None when the heuristic flag set is in force.
    self.flag_groups = None
    #: Winning flag source: "discovered:…", "generated:…", "heuristic"
    #: or "off" (parse stage; surfaced in run stats).
    self.flag_source = None
    #: (reason, detail) pairs for compile-db -> heuristic degradations
    #: (parse stage; surfaced in run stats).
    self.compile_db_fallbacks = []

    # -- gate stage --------------------------------------------------
    #: root -> {"symbols": set, "apis": [...], "api_symbols": {...}},
    #: the static usage surface the websearch/summarize stages consume.
    self.usage = {}
    #: declared file -> reverse include index (C++ declaration attrib).
    self.declared_roots_by_file = []
    #: count of call edges carrying declaration evidence (run stats).
    self.cpp_declared_edges = 0
    #: subset of the above whose declaration resolved through the index.
    self.cpp_attributed_calls = 0
    #: lane root -> lane name for every unresolvable import root.
    self.websearch_lanes = {}

    # -- websearch lane ----------------------------------------------
    #: findings key ("root" or "root|api") -> digest dict.
    self.websearch_findings = {}
    #: searches issued this run (budget accounting).
    self.searches_this_run = 0
    #: per-API cache hits, summaries produced, not-found markers, and
    #: budget-skipped APIs (run stats).
    self.websearch_calls = 0
    self.websearch_cache_hits = 0
    self.websearch_summaries = 0
    self.websearch_not_found = 0
    self.websearch_budget_skipped = 0

    # -- summarize stage ---------------------------------------------
    #: symbol id -> ExtractedSymbol for this run's graph.
    self.graph_symbols = {}
    #: symbol id -> summary produced this run (prompt context for
    #: downstream items; the store holds the persisted copy).
    self.summaries = {}
    #: member id -> ids of items consuming it (cascade-defer lookup).
    self.item_reverse_deps = {}
