"""Protocol contracts for the indexer's dependency seams (step 11).

Stages receive their collaborators through narrow Protocols instead of
reaching through the pipeline object. Structural typing: no runtime
registration needed — any object whose attribute/method surface
matches a Protocol satisfies it (a TestDouble in tests, the real
store/gateway/ledger in production).

Public surface:
  RunStateProtocol   — the per-run state field surface stages read/write
  IndexStoreProtocol — the KV surface stages/persist.py use
  GatewayProtocol    — the LLM surface summarize.py/websearch.py use
  DeferredProtocol   — the ledger surface summarize.py uses
  PackageProtocol    — the identity fields stages read
  ConfigProtocol     — the numeric knobs stages read
  PortValidationError — raised when a stage is constructed with an
                        object missing Protocol surface
"""

import logging
import typing
from typing import (
    Protocol,
    runtime_checkable,
)

_LOG = logging.getLogger(__name__)

__all__ = [
    "ConfigProtocol",
    "DeferredProtocol",
    "GatewayProtocol",
    "IndexStoreProtocol",
    "PackageProtocol",
    "PortValidationError",
    "RunStateProtocol",
]


class PortValidationError(TypeError):
  """A stage received a collaborator missing the Protocol surface it needs.

  Raised at stage-construction time (not call time) so a wiring mistake
  surfaces in the first call of a run instead of mid-stage.
  """


@runtime_checkable
class PackageProtocol(Protocol):
  """Identity fields stages read (never construct — built by the CLI)."""

  package_id: str
  name: str
  version: int
  language: str


@runtime_checkable
class IndexStoreProtocol(Protocol):
  """The KV surface the indexer's stages and persist.py consume."""

  def get(self, kind, key):
    """JSON blob stored under (kind, key), or None if absent."""

  def set(self, kind, key, blob):
    """Store `blob` under (kind, key), replacing any existing value."""

  def delete(self, kind, key):
    """Remove the (kind, key) record if present."""

  def scan(self, kind):
    """Iterate all records of `kind`."""

  def upsert_symbol(self, symbol, dependencies=(), embedding=None, filestamps=()):
    """Insert/replace a symbol row (+deps, +vector, +filestamps)."""

  def upsert_package(self, package):
    """Insert/replace a package row."""

  def set_completed(self, marker):
    """Record a run completion marker."""


@runtime_checkable
class GatewayProtocol(Protocol):
  """The LLM surface the summarize stage and websearch lane consume."""

  def chat_json(self,
                prompt,
                system=None,
                validate=None,
                temperature=None,
                max_tokens=None,
                max_rounds=None):
    """Structured-output call: strict JSON with corrective retries."""

  def embed(self, text):
    """Embedding call: a list of floats (never None) or raises."""

  @property
  def profile(self):
    """The active LlmProfile (GatewayProfileProtocol: embedding_dimension)."""
    ...


@runtime_checkable
class DeferredProtocol(Protocol):
  """The deferred-ledger surface the summarize stage consumes."""

  def members(self):
    """Set of member ids currently carrying a deferral."""

  def count(self):
    """Number of deferred member ids."""

  def mark(self, members, reason, error):
    """Mark `members` as deferred with `reason` and the error's signature."""

  def clear(self, members):
    """Drop deferrals for `members` (repair succeeded)."""

  def lookup(self, members):
    """Deferral record for `members`, or None."""

  def error_signature(self, members):
    """The ledger's `(reason, signature)` string for `members`."""

  def rehydrate(self):
    """Load the ledger from the store (run start)."""

  def persist(self):
    """Write the ledger back to the store (run end)."""

  def prune(self, current):
    """Drop deferrals whose members are no longer in `current`."""


@runtime_checkable
class ConfigProtocol(Protocol):
  """The numeric knobs stages read (mirrors pipeline wiring defaults)."""

  max_summary_chars: int
  max_context_lines: int


@runtime_checkable
class GatewayProfileProtocol(Protocol):
  """What `gateway.profile` must expose (embedding dims for N-09)."""

  embedding_dimension: int


@runtime_checkable
class RunStateProtocol(Protocol):
  """The per-run state surface stages read and write.

  Grouped per owning stage, matching run_state.py's field docs: the
  gate fills declared_roots_by_file / websearch_lanes; parse fills
  file_texts / module_headers / parse_errors / resolve_events /
  flag_groups-source; summarize reads graph_symbols and writes
  summaries; websearch owns the findings + tally fields.
  """

  # -- parse stage (write), summarize stage (read)
  file_texts: typing.Dict[str, str]
  module_headers: typing.Dict[str, object]
  parse_errors: typing.Dict[str, str]
  parse_exceptions: typing.Dict[str, str]
  zero_symbol_files: typing.Dict[str, str]
  resolve_events: typing.List[object]
  flag_groups: typing.Any
  flag_source: typing.Any
  compile_db_fallbacks: typing.List[typing.Tuple[str, str]]

  # -- gate stage (read/write)
  declared_roots_by_file: typing.Dict[str, str]
  websearch_lanes: typing.Dict[str, str]

  # -- summarize stage (read/write)
  graph_symbols: typing.Dict[str, object]
  summaries: typing.Dict[str, str]
  item_reverse_deps: typing.Dict[str, typing.List[str]]

  # -- websearch lane (read/write)
  usage: typing.Dict[str, typing.Dict[str, typing.Any]]
  websearch_findings: typing.Dict[str, object]
  websearch_calls: int
  websearch_cache_hits: int
  websearch_summaries: int
  websearch_not_found: int
  websearch_budget_skipped: int
  searches_this_run: int
  search_rate_limiter: typing.Any
