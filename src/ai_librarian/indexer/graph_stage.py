"""The graph stage: build the symbol dependency graph from parse results.

Owns graph construction formerly living in IndexPipeline._graph_stage.
"""

import logging

from ai_librarian.indexer.graph import SymbolGraph
from ai_librarian.models import disambiguate_overloads

_LOG = logging.getLogger(__name__)


class GraphStage:
  """Build the per-package symbol graph from per-file parse results.

  Runs overload disambiguation, rebinds every symbol id with the
  owning package id (adapters extract package-agnostically and
  prefill an empty prefix), then folds every ExtractedSymbol plus
  its statically-resolvable CallEdges into a SymbolGraph.
  """

  def __init__(self, package, adapters=None):
    """Bind the stage to the package being indexed.

    Args:
      package: PackageRecord of the package under index; its
        package_id fills the adapter-prefilled empty symbol prefix.
      adapters: Per-package adapter instances ({language:
        adapter}) carrying the package's import roots; module-scope
        call candidates are phrased through them so resolution
        matches the parse's minted qualified names.
    """
    self._package = package
    self._adapters = dict(adapters or {})

  def run(self, parse_results):
    """Run the graph stage.

    Args:
      parse_results: dict[str, ParseResult] keyed by relative path.

    Returns:
      SymbolGraph: the populated graph. Its symbol ids carry the
      `{package_id}|{qualified_name}` prefix the store and fetch
      paths key on; the summarize stage reads symbols from
      ``graph.symbols``.
    """
    symbols = []
    for result in parse_results.values():
      symbols.extend(result.symbols)
    symbols = disambiguate_overloads(symbols)
    package_id = self._package.package_id
    symbols = [s.with_package_id(package_id) for s in symbols]
    graph = SymbolGraph(adapters=self._adapters)
    graph.add_symbols(symbols)
    return graph
