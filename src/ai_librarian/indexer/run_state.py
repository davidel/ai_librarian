"""Per-run mutable state for the indexing pipeline, sliced by owner.

One `RunState` instance is created by `IndexPipeline.run()` and handed
explicitly to each stage as a `run()` argument — never stored on a
stage, so nothing here outlives a run and the pipeline object stays
safe to re-run.

The run data is grouped into stage-owned slices:

* `ParseRunData` (``RunState.parse``) — filled by the parse stage:
  file texts, system include dirs, parse diagnostics, compile-flag
  resolution report. Read by the gate (system dirs, resolve events)
  and by stats (diagnostics).
* `GateRunData` (``RunState.gate``) — filled by the gate stage:
  usage surface, declared-root reverse index, attribution counters,
  websearch lanes. Read by websearch and stats.
* `WebSearchRunData` (``RunState.websearch``) — filled by the
  websearch stage: findings and search counters. Read by summarize
  (prompt context) and stats.

Summarize-private working data (current-run summaries, reverse deps,
graph-symbol and module-header views) deliberately does **not** live
here; the summarize stage owns a private context built in its `run()`.

`RunState` re-exposes every sliced field as a flat property during the
transition, so existing stage code keeps working while slices are
migrated stage by stage. New code should use the slices.

Deliberately free of collaborator imports: a state bag must not depend
on the LLM layer, so the websearch rate limiter is built by the stage
that uses it, not here.
"""


class ParseRunData:
  """Parse-stage outputs for one run (owned by `RunState.parse`)."""

  def __init__(self):
    #: rel path -> source text (parse stage), consumed by summarize
    #: prompt blocks and embedding composition.
    self.file_texts = {}
    #: Case-2 system include dirs probed from the clang session, or
    #: None (parse stage; the gate classifies against it).
    self.system_include_dirs = None
    #: rel path -> error note: parse exceptions merged with
    #: zero-symbol files (parse stage; surfaced in run stats).
    self.parse_errors = {}
    #: rel path -> str(exception) for files that crashed parsing
    #: (parse stage; surfaced in run stats).
    self.parse_exceptions = {}
    #: rel path -> note for files that parsed to zero symbols
    #: (parse stage; surfaced in run stats).
    self.zero_symbol_files = {}
    #: clang resolve events (parse stage); the CPP attribution in the
    #: gate stage reduces them to the declared-roots reverse index.
    self.resolve_events = []
    #: count of files the clang session covered this run (parse
    #: stage); >0 means resolve events are authoritative evidence.
    self.session_files_covered = 0
    #: compile_commands.json flag groups per source root (parse stage),
    #: None when the heuristic flag set is in force.
    self.flag_groups = None
    #: Winning flag source: "discovered:…", "generated:…", "heuristic"
    #: or "off" (parse stage; surfaced in run stats).
    self.flag_source = None
    #: (reason, detail) pairs for compile-db -> heuristic degradations
    #: (parse stage; surfaced in run stats).
    self.compile_db_fallbacks = []
    #: every on-disk relative path whose text belongs in the index for
    #: this package (parse stage; GC reconciliation keep-set).
    self.present_files = ()
    #: scope provenance (parse stage; surfaced in run stats): where
    #: the indexing surface came from, how many files it admitted,
    #: and how many tree files it excluded. ``scope_source`` is
    #: "manifest" when at least one adapter declared a surface and
    #: "fallback" when the tree walk stood for every language.
    self.scope_source = "fallback"
    self.scope_files = 0
    self.scope_excluded = 0
    #: every tree-discovered source path (parse stage): the gate's
    #: ambiguity evidence — a spelling with several in-tree homes is
    #: recorded, never guessed.
    self.scope_fallback_files = ()


class GateRunData:
  """Gate-stage outputs for one run (owned by `RunState.gate`)."""

  def __init__(self):
    #: root -> {"symbols": set, "apis": [...], "api_symbols": {...}},
    #: the static usage surface the websearch/summarize stages consume.
    self.usage = {}
    #: declared file -> lane root of the spelling that pulled it in
    #: (gate stage; C++ declaration attribution).
    self.declared_roots_by_file = {}
    #: count of call edges carrying declaration evidence (run stats).
    self.declared_edges = 0
    #: subset of the above whose declaration resolved through the index.
    self.attributed_calls = 0
    #: lane root -> lane name for every unresolvable import root.
    self.websearch_lanes = {}
    #: (includer rel, raw spelling) pairs eliminated by preprocessing
    #: under a flag-bearing session parse (gate stage; auditable
    #: non-fatal tolerance, surfaced in run stats).
    self.eliminated_includes = []
    #: (includer rel, raw spelling) pairs whose spelling has several
    #: in-tree homes: recorded as ambiguous, never guessed, never
    #: fatal (gate stage; surfaced in run stats).
    self.ambiguous_includes = []


class WebSearchRunData:
  """Websearch-stage outputs for one run (owned by `RunState.websearch`)."""

  def __init__(self):
    #: findings key ("root" or "root|api") -> digest dict.
    self.websearch_findings = {}
    #: searches spent this run (run-wide budget meter).
    self.searches_this_run = 0
    #: web searches issued this run.
    self.websearch_calls = 0
    #: per-API digests served from the global TTL cache.
    self.websearch_cache_hits = 0
    #: fresh per-API LLM summaries persisted this run.
    self.websearch_summaries = 0
    #: APIs with a fresh not-found marker this run.
    self.websearch_not_found = 0
    #: APIs skipped because the run-wide search budget ran out.
    self.websearch_budget_skipped = 0


class RunState:
  """All per-run mutable state; created fresh by every `run()` call.

  Flat attribute access is kept during the slice migration: each
  sliced field is a property delegating to `parse`, `gate`, or
  `websearch`. Summarize-private working data lives in the summarize
  stage's private context instead.
  """

  def __init__(self):
    self.parse = ParseRunData()
    self.gate = GateRunData()
    self.websearch = WebSearchRunData()

  @property
  def file_texts(self):
    return self.parse.file_texts

  @file_texts.setter
  def file_texts(self, value):
    self.parse.file_texts = value

  @property
  def system_include_dirs(self):
    return self.parse.system_include_dirs

  @system_include_dirs.setter
  def system_include_dirs(self, value):
    self.parse.system_include_dirs = value

  @property
  def parse_errors(self):
    return self.parse.parse_errors

  @parse_errors.setter
  def parse_errors(self, value):
    self.parse.parse_errors = value

  @property
  def parse_exceptions(self):
    return self.parse.parse_exceptions

  @parse_exceptions.setter
  def parse_exceptions(self, value):
    self.parse.parse_exceptions = value

  @property
  def zero_symbol_files(self):
    return self.parse.zero_symbol_files

  @zero_symbol_files.setter
  def zero_symbol_files(self, value):
    self.parse.zero_symbol_files = value

  @property
  def resolve_events(self):
    return self.parse.resolve_events

  @resolve_events.setter
  def resolve_events(self, value):
    self.parse.resolve_events = value

  @property
  def flag_groups(self):
    return self.parse.flag_groups

  @flag_groups.setter
  def flag_groups(self, value):
    self.parse.flag_groups = value

  @property
  def flag_source(self):
    return self.parse.flag_source

  @flag_source.setter
  def flag_source(self, value):
    self.parse.flag_source = value

  @property
  def compile_db_fallbacks(self):
    return self.parse.compile_db_fallbacks

  @compile_db_fallbacks.setter
  def compile_db_fallbacks(self, value):
    self.parse.compile_db_fallbacks = value

  @property
  def usage(self):
    return self.gate.usage

  @usage.setter
  def usage(self, value):
    self.gate.usage = value

  @property
  def declared_roots_by_file(self):
    return self.gate.declared_roots_by_file

  @declared_roots_by_file.setter
  def declared_roots_by_file(self, value):
    self.gate.declared_roots_by_file = value

  @property
  def declared_edges(self):
    return self.gate.declared_edges

  @declared_edges.setter
  def declared_edges(self, value):
    self.gate.declared_edges = value

  @property
  def attributed_calls(self):
    return self.gate.attributed_calls

  @attributed_calls.setter
  def attributed_calls(self, value):
    self.gate.attributed_calls = value

  @property
  def websearch_lanes(self):
    return self.gate.websearch_lanes

  @websearch_lanes.setter
  def websearch_lanes(self, value):
    self.gate.websearch_lanes = value

  @property
  def websearch_findings(self):
    return self.websearch.websearch_findings

  @websearch_findings.setter
  def websearch_findings(self, value):
    self.websearch.websearch_findings = value

  @property
  def searches_this_run(self):
    return self.websearch.searches_this_run

  @searches_this_run.setter
  def searches_this_run(self, value):
    self.websearch.searches_this_run = value

  @property
  def websearch_calls(self):
    return self.websearch.websearch_calls

  @websearch_calls.setter
  def websearch_calls(self, value):
    self.websearch.websearch_calls = value

  @property
  def websearch_cache_hits(self):
    return self.websearch.websearch_cache_hits

  @websearch_cache_hits.setter
  def websearch_cache_hits(self, value):
    self.websearch.websearch_cache_hits = value

  @property
  def websearch_summaries(self):
    return self.websearch.websearch_summaries

  @websearch_summaries.setter
  def websearch_summaries(self, value):
    self.websearch.websearch_summaries = value

  @property
  def websearch_not_found(self):
    return self.websearch.websearch_not_found

  @websearch_not_found.setter
  def websearch_not_found(self, value):
    self.websearch.websearch_not_found = value

  @property
  def websearch_budget_skipped(self):
    return self.websearch.websearch_budget_skipped

  @websearch_budget_skipped.setter
  def websearch_budget_skipped(self, value):
    self.websearch.websearch_budget_skipped = value
