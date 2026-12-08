"""The run-stats builder: aggregates one package's index run outcome.

Extracted from pipeline.py (step 10 of the refactor plan): the
`stats.update({...})` block in `run()` moves here as `build_run_stats`,
plus the `_LOG.info` line it fed. `pipeline.run()` stays the sole
owner of stage order and calls it at the end of stage 7.

Public surface:
  build_run_stats(state, deferred, base_stats, removed, dep_tree_hash,
                  gate_mapping) — the run summary dict
"""

import logging

_LOG = logging.getLogger(__name__)

__all__ = [
    "build_run_stats",
]


def build_run_stats(state, deferred, base_stats, removed, dep_tree_hash, gate_mapping,
                    package_id):
  """Assemble the run summary `stats` dict (pipeline stage 7 output).

  `base_stats` comes from the summarize stage (symbols / llm_calls /
  skipped_fresh / deferred counters); `removed` / `dep_tree_hash` are
  stage 6/7 products; `gate.mapping` drives the import-verdict map;
  `package_id` feeds the summary log line.
  """
  stats = dict(base_stats)
  stats.update({
      "removed_stale": removed,
      "dep_tree_hash": dep_tree_hash,
      "import_mapping": dict(gate_mapping),
      # 6.5: per-import-root usage surface (distinct APIs / call sites
      # / consumer symbols), computed pre-gate from the parse alone.
      "usage_surface": state.usage,
      # C++ declaration attribution: call edges carrying
      # libclang declaration evidence (declared_path/declared_file),
      # and how many of those attributed to an external lane root
      # through the reverse include index (0 for Python runs and for
      # C++ without libclang).
      "cpp_declared_edges": state.cpp_declared_edges,
      "cpp_attributed_calls": state.cpp_attributed_calls,
      # 6.6: lane decisions + web I/O spent this run. The per-API
      # counters are additive: cache hits (global TTL hits that skipped
      # both search and summary), summaries (fresh LLM summaries
      # persisted globally), not-found markers, and APIs skipped by
      # the run-wide search budget.
      "websearch_lanes": dict(state.websearch_lanes),
      "websearch_calls": state.websearch_calls,
      "websearch_cache_hits": state.websearch_cache_hits,
      "websearch_summaries": state.websearch_summaries,
      "websearch_not_found": state.websearch_not_found,
      "websearch_budget_skipped": state.websearch_budget_skipped,
      "websearch_findings": dict(state.websearch_findings),
      "deferred_symbols": deferred.count(),
      # Parse-health signal: files that failed to parse OR parsed to
      # zero symbols (tree-sitter ERROR nodes), so empty results can
      # never be silently conflated with clean parses.
      "parse_errors": dict(state.parse_errors),
      # Separate parse exceptions (actual crashes) from zero-symbol
      # files (parsed but empty) so the scorer can distinguish them.
      "parse_exceptions": dict(state.parse_exceptions),
      "zero_symbol_files": dict(state.zero_symbol_files),
      # Tally events: `(reason, detail)` pairs for every
      # compile-db -> heuristic degradation this run recorded, plus the
      # winning flag source ("discovered:…", "generated:…", "heuristic",
      # "off") so the run summary states where flags came from.
      "compile_db_fallbacks": list(state.compile_db_fallbacks),
      "flag_source": state.flag_source,
  })
  _LOG.info("Indexed %s: %s symbols, %s llm calls, %s fresh skips, "
            "%s deferred", package_id, stats["symbols"], stats["llm_calls"],
            stats["skipped_fresh"], stats["deferred_symbols"])
  return stats
