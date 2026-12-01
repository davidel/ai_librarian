"""Prompt templates for InstallSpec, Summary, Query & Rerank.

Phase 1 ships the structural templates only; Phase 2/4 wiring fills in
the callers. All templates request strict raw JSON (no code fences).
"""

__all__ = [
    "INSTALL_SPEC_SYSTEM",
    "SUMMARY_CLUSTER_SYSTEM",
    "INSTALL_SPEC_PROMPT",
    "SUMMARY_SYSTEM",
    "SUMMARY_PROMPT",
    "SUMMARY_CLUSTER_PROMPT",
    "QUERY_REWRITE_SYSTEM",
    "QUERY_REWRITE_PROMPT",
    "RERANK_SYSTEM",
    "RERANK_PROMPT",
]

INSTALL_SPEC_SYSTEM = (
    "You are a build-system expert. Given source files of a library,"
    " produce the canonical install & import instructions as STRICT raw"
    " JSON. No markdown, no code fences.")

INSTALL_SPEC_PROMPT = """\
Determine how to install and import the package `{package_name}`.

Evidence (files, manifests):
{evidence}

Return STRICT raw JSON with exactly these fields:
{{
  "method": one of ["pip", "cmake_fetchcontent", "apt", "conan", "vcpkg", "custom"],
  "commands": [shell or cmake commands, most canonical first],
  "import_snippet": "canonical import or include statement",
  "prerequisites": [system packages or notes],
  "derived_from": [file names the evidence came from]
}}
"""

SUMMARY_CLUSTER_SYSTEM = ("You are a precise code reader. Summarize symbols for a"
                          " search index. STRICT raw JSON only. No markdown, no"
                          " code fences.")

SUMMARY_CLUSTER_PROMPT = """\
Summarize a mutually recursive cluster of symbols as one behavioral unit.
Each member gets its own summary; the summaries must be consistent with
each other and with the cluster's shared purpose.

Members and source (with class headers and direct dependency summaries):
{cluster_context}

Dependency summaries (already computed, bottom-up):
{dependency_summaries}

Return STRICT raw JSON with exactly this shape:
{{
  "symbols": [
    {{
      "symbol_id": "the member id given above",
      "summary": "concise behavioral summary, <= {max_summary_chars} characters",
      "parameters_desc": {{"param_name": "semantic meaning"}},
      "returns_desc": "description of return value or side effects"
    }}
  ]
}}
"""

SUMMARY_SYSTEM = ("You are a precise code reader. Summarize symbols for a search"
                  " index. STRICT raw JSON only. No markdown, no code fences.")

SUMMARY_PROMPT = """\
Summarize the symbol `{qualified_name}` for a code-search index.

Signature:
{signature}

Source (with class header and direct dependency summaries):
{source_context}

Return STRICT raw JSON with exactly these fields:
{{
  "summary": "concise behavioral summary, <= {max_summary_chars} characters",
  "parameters_desc": {{"param_name": "semantic meaning and expected structure"}},
  "returns_desc": "description of return value or side effects",
  "keywords": ["5-8 domain and algorithmic keywords"]
}}
"""

QUERY_REWRITE_SYSTEM = (
    "You rewrite natural-language queries into lexical + semantic search"
    " phrasing for a code-symbol index. STRICT raw JSON only.")

QUERY_REWRITE_PROMPT = """\
Rewrite this query for hybrid (BM25 + vector) retrieval over code
symbols: `{query}`

Return STRICT raw JSON with exactly these fields:
{{
  "lexical": "keyword-oriented phrasing",
  "semantic": "intent-oriented phrasing",
  "keywords": ["up to 6 keywords"]
}}
"""

RERANK_SYSTEM = ("You rerank candidate code symbols against a query. STRICT raw JSON"
                 " only.")

RERANK_PROMPT = """\
Query: `{query}`

Candidates (symbol_id, summary):
{candidates}

Return STRICT raw JSON with exactly this field:
{{
  "ranking": ["symbol_id", ...]  # best first, a permutation of the input ids
}}
"""
