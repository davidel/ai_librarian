"""The GC stage: prune stale symbols and deferred ledger entries.

Owns garbage-collection logic formerly living in IndexPipeline._gc_stage.
"""

import logging

_LOG = logging.getLogger(__name__)


class GCStage:
  """Remove symbols whose source files were deleted or renamed.

  Scans the store's package records for the current package, then drops
  any index row whose symbol is no longer present in the graph, and
  prunes the deferred ledger so stale bookkeeping stays truthful.
  """

  def __init__(self, store, package, deferred):
    self._store = store
    self._package = package
    self._deferred = deferred

  def run(self, graph, present_paths=None):
    """Run the GC stage.

    Args:
      graph: SymbolGraph whose keys are the current symbol ids.
      present_paths: Current on-disk stored-file paths. When given and
        the store supports source blobs, references for vanished files
        are removed and unreferenced blobs collected.

    Returns:
      int: number of symbols removed.
    """
    current = set(graph.symbols.keys())
    removed = 0
    package_id = self._package.package_id
    for record in self._store.scan("symbol"):
      if record.get("package_id") != package_id:
        continue
      symbol_id = record.get("symbol_id")
      if symbol_id and symbol_id not in current:
        self._store.delete_symbol(symbol_id)
        self._store.delete("symbol", self._store.side_record_key(symbol_id))
        removed += 1
    # Deferred marks for symbols that vanished from the graph are
    # stale bookkeeping; drop them so the side record stays truthful.
    self._deferred.prune(current)
    if present_paths is not None:
      pruned_files = self._store.delete_package_files(package_id,
                                                      keep_paths=set(present_paths))
      if pruned_files:
        _LOG.info("Pruned %s stale stored source file(s) for %s", pruned_files,
                  package_id)
    return removed
