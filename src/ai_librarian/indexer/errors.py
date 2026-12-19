"""Canonical home for indexer failure types.

`IndexingError` is the operator-visible failure (bad inputs, config
mismatch); `MissingDependenciesError` extends it with the import
gate's fail-fast policy signal (externals resolvable, providers must
be indexed first). `SourceLoadError` lives here too: acquisition is
the first stage of indexing, so its failure type belongs in the same
taxonomy. Call sites import all three from this module.
"""


class IndexingError(Exception):
  """Operator-visible indexing failure (bad inputs, config mismatch)."""


class MissingDependenciesError(IndexingError):
  """The import gate found EXTERNAL dependencies (fail-fast policy)."""


class SourceLoadError(IndexingError):
  """A target cannot be acquired, anchored, or pinned."""
