"""The run-stats builder: aggregates one package's index run outcome.

Extracted from pipeline.py (step 10 of the refactor plan): the
`stats.update({...})` block in `run()` moves here as `build_run_stats`,
plus the `_LOG.info` line it fed. `pipeline.run()` stays the sole
owner of stage order and calls it after the bookkeeping stage.

Public surface:
  RunOutcome — the named bundle of final run artifacts consumed here.
  build_run_stats(outcome) — the run summary dict

The returned dictionary is a compatibility surface for `cli.py` and
the tests; its keys must not change shape. Producers:

  * base keys (`symbols`, `llm_calls`, `skipped_fresh`,
    `deferred_symbols`) — summarize stage, copied from `base_stats`.
  * `removed_stale` — GC stage.
  * `dep_tree_hash` — graph dependency-tree hash.
  * `import_mapping` — gate stage verdicts.
  * `usage_surface`, `cpp_declared_edges`, `cpp_attributed_calls`,
    `websearch_lanes` — gate stage.
  * `websearch_calls`, `websearch_cache_hits`, `websearch_summaries`,
    `websearch_not_found`, `websearch_budget_skipped`,
    `websearch_findings` — websearch stage.
  * `parse_errors`, `parse_exceptions`, `zero_symbol_files`,
    `compile_db_fallbacks`, `flag_source` — parse stage.
"""

import logging

_LOG = logging.getLogger(__name__)

__all__ = [
    "RunOutcome",
    "build_run_stats",
]


class RunOutcome:
  """Final run artifacts consumed by `build_run_stats`.

  A plain named bundle (no dataclass): the pipeline constructs it
  with keywords from the completed run slices and stage outputs.
  """

  def __init__(self, parse_data, gate_data, websearch_data, base_stats, removed,
               dep_tree_hash, gate_mapping, deferred, package_id):
    #: Parse-owned run data (`RunState.parse`).
    self.parse_data = parse_data
    #: Gate-owned run data (`RunState.gate`).
    self.gate_data = gate_data
    #: Websearch-owned run data (`RunState.websearch`).
    self.websearch_data = websearch_data
    #: Summarize-stage base stats dict (copied, never mutated here).
    self.base_stats = base_stats
    #: Stale-symbol count removed by GC.
    self.removed = removed
    #: Graph dependency-tree change-detection hash.
    self.dep_tree_hash = dep_tree_hash
    #: raw_import -> (verdict, target) from the gate.
    self.gate_mapping = gate_mapping
    #: Deferred ledger (counted for `deferred_symbols`).
    self.deferred = deferred
    #: Package identifier for the summary log line.
    self.package_id = package_id


def build_run_stats(outcome):
  """Assemble the run summary `stats` dict from a `RunOutcome`.

  `base_stats` comes from the summarize stage (symbols / llm_calls /
  skipped_fresh / deferred counters); `removed` / `dep_tree_hash` are
  GC/graph products; `gate_mapping` drives the import-verdict map;
  `package_id` feeds the summary log line.
  """
  stats = dict(outcome.base_stats)
  stats.update({
      "removed_stale": outcome.removed,
      "dep_tree_hash": outcome.dep_tree_hash,
      "import_mapping": dict(outcome.gate_mapping),
      # 6.5: per-import-root usage surface (distinct APIs / call sites
      # / consumer symbols), computed pre-gate from the parse alone.
      "usage_surface": outcome.gate_data.usage,
      # Declaration attribution: call edges carrying `declared_file`
      # evidence from a semantic backend, and how many of those
      # attributed to an external lane root through the reverse
      # include index (0 for runs whose backends emit no declaration
      # evidence). Key names are language-neutral: more than one
      # backend may emit evidence.
      "declared_edges": outcome.gate_data.declared_edges,
      "attributed_calls": outcome.gate_data.attributed_calls,
      # 6.6: lane decisions + web I/O spent this run. The per-API
      # counters are additive: cache hits (global TTL hits that skipped
      # both search and summary), summaries (fresh LLM summaries
      # persisted globally), not-found markers, and APIs skipped by
      # the run-wide search budget.
      "websearch_lanes": dict(outcome.gate_data.websearch_lanes),
      "websearch_calls": outcome.websearch_data.websearch_calls,
      "websearch_cache_hits": outcome.websearch_data.websearch_cache_hits,
      "websearch_summaries": outcome.websearch_data.websearch_summaries,
      "websearch_not_found": outcome.websearch_data.websearch_not_found,
      "websearch_budget_skipped": outcome.websearch_data.websearch_budget_skipped,
      "websearch_findings": dict(outcome.websearch_data.websearch_findings),
      "deferred_symbols": outcome.deferred.count(),
      # Parse-health signal: files that failed to parse OR parsed to
      # zero symbols (tree-sitter ERROR nodes), so empty results can
      # never be silently conflated with clean parses.
      "parse_errors": dict(outcome.parse_data.parse_errors),
      # Separate parse exceptions (actual crashes) from zero-symbol
      # files (parsed but empty) so the scorer can distinguish them.
      "parse_exceptions": dict(outcome.parse_data.parse_exceptions),
      "zero_symbol_files": dict(outcome.parse_data.zero_symbol_files),
      # Tally events: `(reason, detail)` pairs for every
      # compile-db -> heuristic degradation this run recorded, plus the
      # winning flag source ("discovered:…", "generated:…", "heuristic",
      # "off") so the run summary states where flags came from.
      "scope_source": outcome.parse_data.scope_source,
      "scope_files": outcome.parse_data.scope_files,
      "scope_excluded": outcome.parse_data.scope_excluded,
      "eliminated_includes": [
          list(pair) for pair in outcome.gate_data.eliminated_includes
      ],
      "ambiguous_includes": [
          list(pair) for pair in outcome.gate_data.ambiguous_includes
      ],
      "compile_db_fallbacks": list(outcome.parse_data.compile_db_fallbacks),
      "flag_source": outcome.parse_data.flag_source,
  })
  _LOG.info("Indexed %s: %s symbols, %s llm calls, %s fresh skips, "
            "%s deferred", outcome.package_id, stats["symbols"], stats["llm_calls"],
            stats["skipped_fresh"], stats["deferred_symbols"])
  return stats
