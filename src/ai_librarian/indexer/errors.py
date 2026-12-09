"""Canonical home for indexer failure types.

`IndexingError` is the operator-visible failure (bad inputs, config
mismatch); `MissingDependenciesError` extends it with the import
gate's fail-fast policy signal (externals resolvable, providers must
be indexed first). Call sites import both from this module.
"""


class IndexingError(Exception):
  """Operator-visible indexing failure (bad inputs, config mismatch)."""


class MissingDependenciesError(IndexingError):
  """The import gate found EXTERNAL dependencies (fail-fast policy)."""
