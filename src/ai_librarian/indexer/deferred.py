"""The deferred ledger: cross-run retry state for failed summarize/embed.

Items whose LLM summary or embedding failed keep structural records
(the symbol stays text-searchable) and are recorded here with reason,
attempt count, and last error. Each run seeds from the package's
`pkg:<id>:deferred` side record, retries within the configured round
budget, and uses the error signature as the no-progress circuit
breaker. The ledger is mutated from worker threads; every map access
is guard-method only — nothing outside this module touches the dict.

Lifecycle across one run (owned by the pipeline order): seeded from
the store in `IndexPipeline.__init__`; mutated by the summarize stage;
pruned by the GC stage; persisted by the bookkeeping stage; counted
by the stats builder.
"""

import threading


class DeferredLedger:
  """Cross-run ledger of items whose summarize/embed failed.

  Args:
    store: index store carrying the `pkg:<id>:deferred` side record.
    package_id: scoping key of that side record.
  """

  def __init__(self, store, package_id):
    self._store = store
    self._package_id = package_id
    self._deferred = {}
    self._lock = threading.Lock()

  def members(self):
    """Set of member ids currently sitting in the ledger."""
    with self._lock:
      return {
          member for entry in self._deferred.values() for member in entry["members"]
      }

  def count(self):
    return len(self.members())

  def mark(self, members, reason, error):
    key = tuple(members)
    with self._lock:
      existing = self._deferred.get(key)
      self._deferred[key] = {
          "members": list(key),
          "reason": reason,
          "attempts": (existing["attempts"] if existing else 0) + 1,
          "last_error": str(error)[:200],
      }

  def clear(self, members):
    with self._lock:
      self._deferred.pop(tuple(members), None)

  def lookup(self, members):
    """Lock-guarded entry read: the ledger is mutated by worker threads."""
    with self._lock:
      return self._deferred.get(tuple(members))

  def error_signature(self, members):
    """Error text of the ledger entry for an item, or None.

    Identifies the item's current failure: two rounds failing with the
    identical `last_error` is no progress (the repair loop's circuit
    breaker); a changed error means the failure moved, which is not
    necessarily progress but is worth retrying.
    """
    entry = self.lookup(members)
    if entry is None:
      return None
    return (entry["reason"], entry["last_error"])

  def rehydrate(self):
    """Seed the ledger from the previous run's side record."""
    stored = self._store.get("symbol", self._store.deferred_key(self._package_id)) or {}
    with self._lock:
      self._deferred = {}
      for key, entry in stored.items():
        members = tuple(key.split(","))
        self._deferred[members] = {
            "members": list(members),
            "reason": entry.get("reason", "llm"),
            "attempts": int(entry.get("attempts", 0)),
            "last_error": entry.get("last_error"),
        }

  def persist(self):
    """Write (or clear) the package's deferred side record."""
    with self._lock:
      entries = {",".join(entry["members"]): entry for entry in self._deferred.values()}
    key = self._store.deferred_key(self._package_id)
    if not entries:
      self._store.delete("symbol", key)
      return
    self._store.set("symbol", key, entries)

  def prune(self, current):
    """Drop ledger entries whose members left the graph.

    Deferred marks for symbols that vanished from the graph are
    bookkeeping-only; drop them so the side record stays truthful.
    """
    with self._lock:
      for key, entry in list(self._deferred.items()):
        entry["members"] = [m for m in entry["members"] if m in current]
        if not entry["members"]:
          del self._deferred[key]
