"""MCP server: `search_library` + `fetch_symbol_source` (4.4).

Exposes the two Phase-4 query operations as MCP tools over stdio
(the transport every MCP client launches by default) or Streamable
HTTP (`mcp --transport http`) for a shared, resident server. The tool surface is
deliberately exactly two entries so an agent either discovers existing
functionality (`search_library`) or reads what it found
(`fetch_symbol_source`); both return the engine's plain dicts, which
the SDK serializes as structured content.

Architecture: MCP is a thin translation layer over the existing
`SearchEngine` and `SourceFetcher`. It does not reimplement search or
source resolution — it adapts the engine's dict output into MCP
`CallToolResult` objects and converts `ToolError` into structured MCP
tool errors (so the server loop never crashes on a bad symbol_id).

Two-phase discovery protocol over MCP:

  Phase 1 — `search_library(query, language, limit)`:
    Client sends natural language; server calls
    `SearchEngine.search()` which runs query rewrite (LLM, degradable)
    -> hybrid recall (FTS5 + vec0) -> RRF -> LLM rerank (degradable)
    -> materialization. Returns agent-lean dicts:
      {symbol_id, qualified_name, kind, signature, summary,
       package_id, package_name}

  Phase 2 — `fetch_symbol_source(symbol_id, include_internal_deps)`:
    Client sends a symbol_id from Phase 1 results; server calls
    `SourceFetcher.fetch()` which resolves the symbol to actual source:
      1. Stored text (slice the definition span from the indexed bytes)
      2. Unavailable (no stored text covers the span)
    Optionally attaches depth-1 cross-package internal deps.

Why exactly two tools: an agent either discovers functionality
(`search_library`) or reads what it found (`fetch_symbol_source`).
More tools would dilute the protocol surface without adding
capability — the engine already does the real work.

The `mcp` package is an optional extra: importing this module never
requires it, and `build_server` raises a loud, actionable ImportError
when the extra is missing. All logging stays on stderr — stdout is
reserved for the JSON-RPC protocol once `serve` runs.
"""

import logging
from typing import Literal

from ai_librarian import service
from ai_librarian.config.defaults import QUERY_SEARCH_LIMIT
from ai_librarian.models import LANGUAGE_TAGS

#: Canonical language keys advertised in the `search_library` schema.
Language = Literal["cpp", "go", "java", "js", "python", "rust", "sv", "ts"]

assert set(Language.__args__) == set(LANGUAGE_TAGS), \
    "MCP Language Literal must mirror models.LANGUAGE_TAGS"

_LOG = logging.getLogger("ai_librarian.mcp")

_SERVER_NAME = "ai-librarian"
_SERVER_INSTRUCTIONS = (
    "Before writing new utility code, search the indexed library with "
    "search_library; take the top result's symbol_id and pass it to "
    "fetch_symbol_source to read the real implementation (signature, "
    "docstring, source lines) before reimplementing anything. Prefer "
    "indexing a package with `ai-librarian index` first if the library "
    "fetch_symbol_source also returns a `package` block describing "
    "how the library is meant to be present (provisioning is a "
    "precondition to check, not a command to run).")


def search_library_tool(engine,
                        query,
                        language,
                        limit=QUERY_SEARCH_LIMIT,
                        rewrite=True,
                        rerank=True):
  """MCP `search_library`: hybrid recall + RRF + optional LLM stages.

  Returns the engine's agent-lean dicts (no source text — use
  `fetch_symbol_source` for that). An empty index raises `LookupError`,
  which surfaces as a tool error telling the caller to index first.
  """
  try:
    return engine.search(query, language, limit=limit, rewrite=rewrite, rerank=rerank)
  except (LookupError, ValueError) as exc:
    raise _tool_error(str(exc)) from exc


def fetch_symbol_source_tool(fetcher, symbol_id, include_internal_deps=False):
  """MCP `fetch_symbol_source`: stored source text for one symbol.

  Returns the fetcher's dict (source_text, source_location,
  and — when requested — depth-1 cross-package internal deps). Unknown
  ids raise `LookupError`; malformed ones `ValueError`; both surface as
  tool errors.
  """
  try:
    return fetcher.fetch(symbol_id, include_internal_deps=include_internal_deps)
  except (LookupError, ValueError) as exc:
    raise _tool_error(str(exc)) from exc


def _tool_error(message):
  """ToolError for a refused request (never crashes the server loop)."""
  from mcp.server.mcpserver.exceptions import ToolError
  return ToolError(message)


def build_server(config, store, gateway):
  """Assemble the MCPServer with exactly the two v1 tools.

  Imports `mcp` lazily so the package imports clean without the extra;
  a missing install raises an ImportError that names the remedy. The
  engine/fetcher pair is built once here and captured by the tool
  closures, sharing the caller's store and gateway. Style note: the two
  registered inner functions are the only annotated functions in the
  package — the SDK derives each tool's JSON schema from the
  annotations, and unannotated parameters are advertised as strings.
  """
  try:
    from mcp.server.mcpserver import MCPServer
  except ImportError as exc:
    raise ImportError("The MCP server requires the optional 'mcp' extra; install it "
                      "with: pip install 'ai-librarian[mcp]'") from exc
  engine, fetcher = service.query_services(config, store, gateway)
  server = MCPServer(
      name=_SERVER_NAME,
      instructions=_SERVER_INSTRUCTIONS,
  )

  @server.tool(
      name="search_library",
      description="Search the indexed library for symbols of one language "
      "matching a natural-language query. Returns ranked results with "
      "symbol ids, signatures and summaries (no source text; fetch it "
      "with fetch_symbol_source).",
  )
  def search_library(query: str,
                     language: Language,
                     limit: int = QUERY_SEARCH_LIMIT,
                     rewrite: bool = True,
                     rerank: bool = True):
    return search_library_tool(engine,
                               query,
                               language,
                               limit=limit,
                               rewrite=rewrite,
                               rerank=rerank)

  @server.tool(
      name="fetch_symbol_source",
      description="Fetch the full source of one symbol by its symbol_id "
      "(as returned by search_library): the exact text stored in the "
      "index at indexing time, or an honest unavailable result when no "
      "stored text covers the symbol. "
      "Set include_internal_deps to also pull direct callees that live in "
      "other packages. The result also carries a `package` block "
      "describing how the owning library is meant to be present; its "
      "`provisioning` (which may be null when no install spec was "
      "generated) is a precondition to check, not a command to run. "
      "`verification` meanings: 'manifest' = install name cross-checked "
      "against the package manifest; 'unverified' = model proposal, "
      "not cross-checked; 'stripped' = generation refused, consult "
      "`derived_from`. Each result also carries an `interpretation` "
      "(how to import or include the symbol; kind 'unknown' when "
      "nothing honest can be derived) and the package block's `link` "
      "(CMake targets) and `invocation` (console scripts) when "
      "declared. Provenance values: 'derived' = computed from the "
      "tree, 'manifest' = declared in a manifest, 'unverified' = "
      "model proposal, 'unknown' = nothing known.",
  )
  def fetch_symbol_source(symbol_id, include_internal_deps=False):
    return fetch_symbol_source_tool(fetcher,
                                    symbol_id,
                                    include_internal_deps=include_internal_deps)

  return server


def serve(config):
  """Run the MCP server until the client disconnects.

  Opens the store, serves on the configured transport (blocking),
  and always closes the store afterwards. Callers get no return
  value; errors propagate. Stdio serves one client until stdin EOF;
  HTTP accepts sessions until the process is terminated.
  """
  store = service.open_store(config)
  try:
    gateway = service.open_gateway(config)
    server = build_server(config, store, gateway)
    mcp_cfg = config.mcp
    if mcp_cfg["transport"] == "http":
      _LOG.info("ai-librarian MCP server listening on http://%s:%s%s", mcp_cfg["host"],
                mcp_cfg["port"], mcp_cfg["path"])
      server.run(transport="streamable-http",
                 host=mcp_cfg["host"],
                 port=mcp_cfg["port"],
                 streamable_http_path=mcp_cfg["path"],
                 stateless_http=mcp_cfg["stateless"])
    else:
      _LOG.info("ai-librarian MCP server listening on stdio")
      server.run(transport="stdio")
  finally:
    store.close()


def main():
  """Console entrypoint (`ai-librarian-mcp`): logging + serve loop."""
  from ai_librarian.logging_setup import setup_logging
  setup_logging(log_level="info")
  config = service.discover_config()
  serve(config)
  return 0


if __name__ == "__main__":
  import sys
  sys.exit(main())
