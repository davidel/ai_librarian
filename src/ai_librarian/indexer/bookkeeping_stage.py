"""The bookkeeping stage: tail-of-run persistence.

Owns tail-of-run persistence formerly living at the end of
IndexPipeline.run(): upsert_package, dep_tree_hash, import verdicts,
deferred ledger, completion marker.
"""

import logging

_LOG = logging.getLogger(__name__)


class BookkeepingStage:
  """Persist run bookkeeping after summarize + GC.

  Writes are ordered so a crashed run leaves partial verdicts and the
  hash record available for retries, while the completion marker is
  written last (only set when everything before it succeeded).
  """

  def __init__(self, store, package, deferred):
    self._store = store
    self._package = package
    self._deferred = deferred

  def run(self, gate_mapping, dep_tree_hash):
    """Run the bookkeeping stage.

    Args:
      gate_mapping: raw_import -> (verdict, target) from the gate.
      dep_tree_hash: str change-detection hash.

    Side effects:
      upsert_package, set(dep_tree_hash), set(imports verdicts),
      deferred.persist(), set_completed.
    """
    # Persist bookkeeping
    self._store.upsert_package(self._package)
    self._store.set("symbol", self._store.dep_tree_key(self._package.package_id),
                    {"hash": dep_tree_hash})
    # Package-level import verdicts: the CLI's auto-index reads these
    # to discover recursive indexing targets without re-parsing. Keys
    # are the raw import strings; bookkeeping records are excluded
    # from GC by the `pkg:` prefix. Persisted *before* the completion
    # marker so a crashed run's partial verdicts survive for retries.
    self._store.set("symbol", self._store.imports_key(self._package.package_id), {
        raw: list(verdict) for raw, verdict in gate_mapping.items()
    })
    # Deferred-ledger bookkeeping: persist what failed this run so the
    # next one repairs it (empty ledger deletes the previous record).
    self._deferred.persist()
    self._store.set_completed(
        f"package:{self._package.package_id}:{self._package.version}")
