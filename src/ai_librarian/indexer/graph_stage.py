"""The graph stage: build the symbol dependency graph from parse results.

Owns graph construction formerly living in IndexPipeline._graph_stage.
"""

import logging

from ai_librarian.indexer.graph import SymbolGraph
from ai_librarian.models import disambiguate_overloads

_LOG = logging.getLogger(__name__)


class GraphStage:
  """Build the per-package symbol graph from per-file parse results.

  Runs overload disambiguation, then folds every ExtractedSymbol plus
  its statically-resolvable CallEdge evidence into the graph.
  """

  def __init__(self, package):
    self._package = package

  def run(self, state, parse_results):
    """Run the graph stage.

    Args:
      state: RunState (mutated: graph_symbols).
      parse_results: dict[str, ParseResult] keyed by relative path.

    Returns:
      SymbolGraph: the populated graph.
    """
    symbols = []
    for result in parse_results.values():
      symbols.extend(result.symbols)
    symbols = disambiguate_overloads(symbols)
    state.graph_symbols = {s.symbol_id: s for s in symbols}
    graph = SymbolGraph()
    graph.add_symbols(symbols)
    return graph
