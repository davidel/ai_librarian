"""The indexing pipeline: parse, classify imports, summarize, persist.

Stage order (each stage feeds the next):

1. **Parse** every source file through its language adapter. Per-file
   errors are logged and skipped (the failure policy: skip+warn+tally,
   never crash the run).
2. **Import gate** — classify every import/include root: INTERNAL
   (package-internal module or an already-indexed package), KNOWN
   (ecosystem registry, Python stdlib, or C++ language headers), or
   EXTERNAL. The default policy halts *before any symbol LLM call*
   when unresolved externals remain; a later `--auto-index` converts
   some of these into recursive indexing targets instead.
3. **Graph** — build the SymbolGraph from CallEdge evidence, collapse
   SCCs, compute topological levels so clusters summarize bottom-up.
4. **Summarize** — level barriers with a thread pool *within* a level
   (same-level clusters cannot depend on each other, so same-level
   concurrency is race-free by construction). A whole SCC is one LLM
   call; a class summarizes after its methods, with their summaries in
   context. Every produced `SymbolMetadata` is upserted in a single
   transaction immediately after its call, so a crash resumes without
   redundant LLM spend.
5. **GC** — symbols still stored for this package whose files no
   longer parse out of the tree are removed.

Design notes:

* *Why re-parse every run instead of trusting filestamps?* A stored
  size/mtime stamp matches trees that changed under the same stamp
  (``rsync -a``); more importantly the call graph needs `calls` data
  that `SymbolMetadata` deliberately does not carry (it is a search
  record, not a parse record). Parsing is cheap and deterministic;
  *LLM calls* are what the freshness logic must avoid. Per-file
  stamps (with content hash) are still written so a future watch mode
  can short-circuit the walk.
* *Why per-symbol side records (`index:<symbol_id>`)?* The freshness
  decision needs a summary-input fingerprint (a dependency's summary
  changes when its source changes) and `SymbolMetadata` is a frozen
  contract; a side KV record adds bookkeeping without schema churn.
* *Why is the import mapping not persisted across runs?* It is
  derivable in milliseconds and depends on mutable configuration
  (registry entries, newly indexed packages); persisting it would
  trade a real staleness hazard for negligible savings. The verdict
  for every raw import is returned in the run stats instead.
* *Why do extension-less bracket includes classify as KNOWN?*
  ``#include <vector>``-style headers are language-provided by
  definition; path-prefixed system includes (``eigen3/Eigen/Dense``)
  are checked against the ecosystem registry by their first segment.
* *Why does the class summary input hash include method summaries?*
  Editing a method body changes the method's summary; the class
  summary must then be refreshed too, or the index drifts out of sync
  with the code it describes.
* *Why is the websearch lane per-API now?* A root-level digest is a
  raw 2000-char excerpt whose top hit rarely targets the APIs the
  package actually calls, and every symbol re-derives API knowledge
  from it. One search per used API, LLM-summarized once into a global
  TTL cache (``websearch:api:{root}:{api}``), gives every package a
  crisp context line without re-searching or re-summarizing. Roots
  with no usage evidence keep the root-level search (no API to
  target); summary failures persist nothing so "summary present" ⇔
  "LLM verified".
"""

import concurrent.futures
import hashlib
import logging
import os
import threading
import time

from ai_librarian.config.defaults import (
    INDEXER_DEFERRED_RETRY_ROUNDS,
    INDEXER_MAX_WORKERS,
)
from ai_librarian.indexer.graph import SymbolGraph
from ai_librarian.indexer.include_index import build_reverse_index
from ai_librarian.indexer.source_loader import gitignore_dirs, is_ignored_dir
from ai_librarian.indexer.usage import aggregate_usage
from ai_librarian.llm import prompts
from ai_librarian.llm.gateway import GatewayError, RateLimiter
from ai_librarian.models import (
    ModuleImports,
    SourceCoordinate,
    SymbolMetadata,
    content_digest,
    disambiguate_overloads,
)

# Importing the adapter modules performs their `register_adapter`
# side effect; `get_adapter` dispatch stays empty without this.
from ai_librarian.parsing import (
    cpp_adapter,  # noqa: F401
    python_adapter,  # noqa: F401
)
from ai_librarian.parsing.base import (
    ParseResult,
    adapter_for_language,
    get_adapter,
    languages,
)
from ai_librarian.parsing.compile_db import (
    DEFAULT_GENERATE_TIMEOUT_S,
    DEFAULT_MAX_GROUPS,
    build_flag_groups,
    resolve_flag_source,
)
from ai_librarian.parsing.executor import ParseExecutor
from ai_librarian.parsing.proto import ParseRequest
from ai_librarian.parsing.registry import (
    EcosystemClassification,
    KnownEcosystemRegistry,
)
from ai_librarian.storage.base import EmbeddingDimensionError

__all__ = [
    "IndexingError",
    "MissingDependenciesError",
    "IndexPipeline",
    "ImportGate",
    "module_context_block",
    "IMPORT_INTERNAL",
    "IMPORT_KNOWN",
    "IMPORT_EXTERNAL",
    "IMPORT_EXTERNAL_UNRESOLVABLE",
]

_LOG = logging.getLogger(__name__)


def module_context_block(header, cap=15):
  """The `Module context:` prompt block for one file's header.

  Import/include lines, using-directives, alias bindings, and module
  globals (name = value preview), each section capped at `cap` lines
  with a "(+N more)" marker when truncated. Empty when the header is
  None or carries nothing. The cap is the `max_context_lines` config
  value; the globals shown here include ones promoted to searchable
  "global" symbols.
  """
  if header is None:
    return ""
  lines = []
  if header.import_lines:
    for line in header.import_lines[:cap]:
      lines.append(f"  {line}")
    if len(header.import_lines) > cap:
      lines.append(f"  (+{len(header.import_lines) - cap} more)")
  if header.using_directives:
    for directive in header.using_directives[:cap]:
      lines.append(f"  {directive}")
    if len(header.using_directives) > cap:
      lines.append(f"  (+{len(header.using_directives) - cap} more)")
  if header.bindings:
    shown = ", ".join(header.bindings[:cap])
    more = ("" if len(header.bindings) <= cap else
            f" (+{len(header.bindings) - cap} more)")
    lines.append(f"  Bindings: {shown}{more}")
  if header.constants:
    for name, preview in header.constants[:cap]:
      lines.append(f"  {name} = {preview}")
    if len(header.constants) > cap:
      lines.append(f"  (+{len(header.constants) - cap} more)")
  if not lines:
    return ""
  return "Module context:\n" + "\n".join(lines)


class _EmbeddingError(Exception):
  """Embedding failed after the structural row was persisted.

  Raised by ``_upsert_member`` so the item lands in the deferred
  ledger while the symbol stays text-searchable (summary, no vector).
  """


# Minimal summary entry for structural-only metadata: items deferred
# before (or without) an LLM response get empty-summary records that
# the repair pass overwrites.
_NO_SUMMARY_ENTRY = {
    "summary": "",
    "returns_desc": None,
    "parameters_desc": {},
}

#: Verdicts recorded in the run stats' import mapping.
IMPORT_INTERNAL = "INTERNAL"
IMPORT_KNOWN = "KNOWN"
#: External with source found under the configured lookup paths — the
#: CLI's auto-index pass can resolve it (deps-first indexing lane).
IMPORT_EXTERNAL = "EXTERNAL"
#: External whose source cannot be located anywhere local — the lane
#: choice (websearch vs fail) decided by the gate stage and policy,
#: never by guessing.
IMPORT_EXTERNAL_UNRESOLVABLE = "EXTERNAL_UNRESOLVABLE"


def _now():
  """Epoch seconds for the per-API cache records' ``ts`` field."""
  return int(time.time())


def _validate_api_summary(raw):
  """chat_json validator for the per-API summary response.

  Requires the JSON object to carry a non-empty string "summary" so a
  vacuous reply fails validation and triggers the gateway's corrective
  retry instead of persisting an empty summary.
  """
  if not isinstance(raw, dict):
    return "response must be a JSON object"
  if not isinstance(raw.get("summary"), str) or not raw.get("summary").strip():
    return "field 'summary' must be a non-empty string"
  return None


class IndexingError(Exception):
  """Operator-visible indexing failure (bad inputs, config mismatch)."""


class MissingDependenciesError(IndexingError):
  """The import gate found EXTERNAL dependencies (fail-fast policy)."""


def _normalized(name):
  """Canonical package/import-root name for index and local matching.

  Lowercase with dashes mapped to underscores: dashes appear in dist
  names (``requests-toolbelt``) but never in import statements. Kept
  as a package-level helper because the gate's *index map* and the
  package-root anchor are language-independent, while per-root
  normalization during matching is adapter-owned (see
  ``ImportGate._match``).
  """
  return name.lower().replace("-", "_")


def _resolve_external_source(root, source_lookup_paths):
  """Probe lookup paths for an importable root's directory (CLI parity).

  Mirrors `cli._resolve_cli_target` for non-URL candidates: a directory
  named after the root under one of the lookup paths. Returns the
  absolute probe path or None. Kept in sync with the CLI by the shared
  semantics documented in both docstrings.

  Args:
    root: first component of a dotted import (the importable name).
    source_lookup_paths: configured directories to probe (may be empty).

  Returns:
    str | None: absolute path of the located directory, else None.
  """
  for lookup_path in source_lookup_paths or ():
    probe = os.path.join(os.path.expanduser(lookup_path), root)
    if os.path.isdir(probe):
      return probe
  return None


#: Directory name the session persists its AST artifacts under
#: (colocated with the index store). Its wrapper files are session
#: bookkeeping; when the store sits inside the indexed workspace the
#: walk must never treat them as package sources.
_SESSION_CACHE_DIRNAME = "clang-session"


def _walk_source_files(workspace):
  """Package-root-relative paths of all files, sorted, caches skipped.

  Skips the loader's `_IGNORED_DIRS`, the session's cache directory,
  and the package root's `.gitignore` rules (`gitignore_dirs`), so
  user-ignored directories and session bookkeeping never enter the
  index or the usage census.
  """
  gitignore = gitignore_dirs(workspace)
  for current, dirs, files in os.walk(workspace):
    dirs[:] = sorted(
        d for d in dirs
        if not is_ignored_dir(d, gitignore) and d != _SESSION_CACHE_DIRNAME)
    for name in sorted(files):
      full = os.path.join(current, name)
      rel = os.path.relpath(full, workspace).replace(os.sep, "/")
      yield rel, full


def _file_stamp(full_path):
  stat = os.stat(full_path)
  return {"size": stat.st_size, "mtime": stat.st_mtime_ns}


class ImportGate:
  """Resolve raw imports to INTERNAL / KNOWN / EXTERNAL verdicts.

  Language-specific import grammar (root extraction, builtin-root set,
  matching normalization) lives on the per-language adapter; this
  class only wires the shared verdict ladder (local → indexed →
  registry → builtin → external) into it.

  The mapping is built once per run (never persisted — module
  docstring explains why) and returned in the run stats.
  """

  def __init__(self, indexed_names, system_include_dirs=None):
    self._index = {_normalized(name): name for name in indexed_names}
    #: Case-2 directories of the three-case include rule: bracket
    #: includes whose target exists under one of these are SYSTEM
    #: (globally known package — no indexing, no websearch). The
    #: pipeline passes the clang backend's probed toolchain search
    #: path; ``None`` degrades to the adapter's fallback contract.
    self._system_include_dirs = system_include_dirs
    self._adapter_for = {}
    self.mapping = {}

  def _adapter(self, language):
    """Resolve (and cache) the adapter owning one language tag."""
    adapter = self._adapter_for.get(language)
    if adapter is None:
      adapter = adapter_for_language(language)
      if adapter is None:
        raise ValueError(f"No adapter registered for language {language!r}")
      self._adapter_for[language] = adapter
    return adapter

  def classify(self, raw_import, language, local_modules):
    """Classify one raw import string; verdicts cached per run."""
    cache_key = f"{language}:{raw_import}"
    if cache_key not in self.mapping:
      adapter = self._adapter(language)
      self.mapping[cache_key] = self._resolve(adapter, raw_import, local_modules)
    return self.mapping[cache_key]

  def _resolve(self, adapter, raw_import, local_modules):
    """Shared ladder over adapter-declared root candidates.

    Data formats:
      * ``raw_import`` — the verbatim import string as written in source,
        e.g. ``"pandas"``, ``"numpy.linalg"``, ``"<vector>"``,
        ``'"my_module"'``, ``"my_package.submodule"``.
      * ``roots`` — list of candidate root strings extracted by the
        language adapter from ``raw_import``, e.g. ``["pandas"]``,
        ``["numpy"]``, ``["my_package"]``.
      * ``local_modules`` — set of module names that exist inside the
        package being indexed (e.g. ``{"core", "utils", "models"}``).
      * Return value — a ``(verdict, target)`` tuple where ``verdict``
        is one of ``IMPORT_INTERNAL``, ``IMPORT_KNOWN``,
        ``IMPORT_EXTERNAL``, ``IMPORT_EXTERNAL_UNRESOLVABLE`` and
        ``target`` is either ``None`` or a string like
        ``"package:absl-py"`` for internal-already-indexed packages.
    """
    roots = adapter.import_roots(raw_import)
    if not roots:
      # Extension-less bracket includes with no path are language
      # headers (``<vector>``): KNOWN by definition.
      return (IMPORT_KNOWN, None)
    for root in roots:
      verdict, target = self._match(adapter, root, local_modules, raw_import)
      if verdict != IMPORT_EXTERNAL:
        return verdict, target
    if adapter.is_builtin_import(raw_import, roots, self._system_include_dirs):
      # Case 2 of the three-case include rule: a bracket include whose
      # target exists under a real system include dir is a SYSTEM
      # include of a globally known package — the LLM knows it; no
      # indexing, no websearch. With no probed toolchain the adapter's
      # fallback covers compiler-internal names (``bits/`` etc.).
      return (IMPORT_KNOWN, None)
    return (IMPORT_EXTERNAL, raw_import)

  def _match(self, adapter, root, local_modules, raw_import):
    """Ladder shared by all languages: local, indexed, registry."""
    normalized = adapter.normalize_root(root)
    if root in local_modules or normalized in local_modules:
      return (IMPORT_INTERNAL, None)
    indexed = self._index.get(normalized)
    if indexed is not None:
      return (IMPORT_INTERNAL, f"package:{indexed}")
    if KnownEcosystemRegistry.classify(root) is EcosystemClassification.KNOWN:
      return (IMPORT_KNOWN, None)
    return (IMPORT_EXTERNAL, raw_import)


class IndexPipeline:
  """Drive one package through parse → gate → graph → summarize → GC."""

  def __init__(self,
               store,
               gateway,
               package,
               workspace,
               max_workers=INDEXER_MAX_WORKERS,
               deferred_retry_rounds=INDEXER_DEFERRED_RETRY_ROUNDS,
               source_lookup_paths=(),
               websearch_config=None,
               web_searcher=None,
               fetch_url_fn=None,
               clang_session=None,
               compile_commands=None,
               compile_db_timeout_s=None,
               compile_db_max_groups=None,
               max_summary_chars=300,
               max_context_lines=15,
               parse_idle_timeout_s=120,
               parse_pool=None):
    self._parse_idle_timeout_s = float(parse_idle_timeout_s)
    #: Optional shared ParseWorkerPool. Concurrency-safe by design:
    #: each leased child serves one request at a time on its own pipe,
    #: so concurrent callers (parallel wave threads) never share one.
    self._parse_pool = parse_pool
    self._store = store
    self._gateway = gateway
    self._package = package
    self._workspace = workspace
    self._clang_session = clang_session
    self._max_summary_chars = int(max_summary_chars)
    self._max_context_lines = max(1, int(max_context_lines))
    self._max_workers = max(1, int(max_workers))
    #: Extra worker rounds over still-deferred items whose dependencies
    #: completed during the run; heals transient LLM failures in-run.
    self._deferred_retry_rounds = max(0, int(deferred_retry_rounds))
    self._source_lookup_paths = list(source_lookup_paths or ())
    self._websearch_config = websearch_config
    self._web_searcher = web_searcher
    self._fetch_url_fn = fetch_url_fn
    #: compile_commands.json resolution, resolved once per run,
    #: lazily on first C++ parse.
    self._compile_commands = compile_commands
    self._compile_db_timeout_s = compile_db_timeout_s
    self._compile_db_max_groups = compile_db_max_groups
    self._flag_groups = None
    self._flag_source = None
    #: compile-db → heuristic degradations, one `(reason, detail)` pair
    #: per contract ("every fallback records a tally event with the
    #: reason"); surfaced in the run stats for the
    #: CLI's failure tally.
    self.compile_db_fallbacks = []
    self._file_texts = {}
    self._module_headers = {}
    self._summaries = {}
    self._graph_symbols = {}
    self._usage = {}
    # C++ declaration attribution (see the gate stage): lane root
    # per absolute declared-file realpath; empty for Python runs.
    self._declared_roots_by_file = {}
    self.cpp_declared_edges = 0
    self.cpp_attributed_calls = 0
    #: per-unresolvable-root lane decision, filled by the gate stage.
    self._websearch_lanes = {}
    #: findings keys -> digest, seeded from the persisted side record
    #: at run start and extended by the lane. Key shapes: a bare
    #: ``root`` for zero-API root-level digests, ``f"{root}|{api}"``
    #: for per-API digests (strings because the findings dict is
    #: JSON-serialized into stats and the side record). Per-API entries
    #: are re-read from the global TTL cache each run — only bare-root
    #: fallback digests are seeded into this dict from the side record
    #: (an expired per-API digest must not resurrect via the per-package
    #: record).
    self._websearch_findings = {}
    #: run tally input: websearch calls issued by the lane.
    self.websearch_calls = 0
    #: run-wide search budget counter (see _ensure_search_budget).
    self._searches_this_run = 0
    #: Optional websearch rate limiter (requests/minute) built from
    #: config; None = unlimited (acquire() is then never called).
    self._search_rate_limiter = None
    if websearch_config is not None and websearch_config.get(
        "requests_per_minute") is not None:
      self._search_rate_limiter = RateLimiter(websearch_config["requests_per_minute"])
    #: run tally counters for the per-API lane (additive in stats):
    self.websearch_cache_hits = 0
    self.websearch_summaries = 0
    self.websearch_not_found = 0
    self.websearch_budget_skipped = 0
    #: Item-level deferral ledger (repair-pass bookkeeping): key is the
    #: tuple of the item's member ids, value carries reason ("llm",
    #: "embed" or "cascade:<member>"), attempts and the last error.
    #:
    #: Data format:
    #:   self._deferred = {
    #:     ("symbol:pkg:a.b.c", "symbol:pkg:a.b.d"): {
    #:       "reason": "llm",          # or "embed" / "cascade:symbol:x.y.z"
    #:       "attempts": 2,            # how many times retried so far
    #:       "last_error": "rate limit" # str, None if first attempt
    #:     },
    #:     ("symbol:pkg:x.y",): {
    #:       "reason": "cascade:symbol:pkg:a.b.c",
    #:       "attempts": 0,
    #:       "last_error": None
    #:     }
    #:   }
    #:
    #: Seeded from the persisted side record, pruned by GC, persisted
    #: back at run end so the next run repairs only what failed.
    self._deferred = {}
    #: member id -> items consuming it as a dependency (cascade skip).
    #:
    #: Data format:
    #:   self._item_reverse_deps = {
    #:     "symbol:pkg:a.b.c": ["symbol:pkg:x.y", "symbol:pkg:m.n"],
    #:   }
    #: If a dependency item defers, all items in its reverse-dep list
    #: are cascade-skipped with reason "cascade:<dep_member_id>".
    self._item_reverse_deps = {}
    #: Guard for ``_deferred``: mutated from worker threads.
    self._deferred_lock = threading.Lock()
    #: clang-session state: extracted resolution events (INTERNAL /
    #: EXTERNAL rung evidence for the gate), filled by the parse stage.
    self._resolve_events = []
    #: AST persistence dir for the session; colocated with the index
    #: store so a non-`:memory:` sqlite backend reuses its directory.
    self._session_cache_dir = (os.path.join(
        os.path.dirname(os.path.realpath(store.path)), "clang-session") if getattr(
            store, "path", None) not in (None, "", ":memory:") else None)

  def run(self):
    """Index the package; returns a stats dict for logging/tests.

    Seven-stage pipeline, each stage feeds the next.

    Data flow between stages (what each produces/consumes):

      Stage   Method               Input                    Output
      -----   ------               ------                   ------
      1       _parse_stage()       source files on disk     dict[str, ParseResult]
                                                 keyed by relative path (posix sep)
      2       _gate_stage()        ParseResult dict         ImportGate mapping
                                                 raw_import -> (verdict, target)
                                                 verdict: INTERNAL/KNOWN/EXTERNAL/
                                                 EXTERNAL_UNRESOLVABLE
      3       _websearch_stage()   gate's EXTERNAL list     websearch_findings dict
                                                 pkg:{id}:websearch_findings
      4       _graph_stage()       ParseResult dict         SymbolGraph (nodes+edges)
      5       _summarize_stage()   graph + parse results   summaries per symbol
      6       GC                   deferred ledger          pruned deferred items
      7       persist              summaries + symbols      KV + FTS + vec rows

    Stage 2 raises MissingDependenciesError if any externals are
    resolvable (must index providers first). Stage 3 degrades on
    network failure (warned skip, never fatal). Stages 4-7 are atomic
    within the store transaction.

    Stage 1: parse — C++ uses single clang-session covering pass
    (one libclang TU per file, memoized toolchain probe) and hard
    requires libclang-ng: a package without the session fails loudly
    (install the indexer extra). Other languages use per-file adapter
    parse. Failures are logged + skipped, never crash (skip+warn+tally).

    Stage 2: import gate — classify every import root:
    INTERNAL (package-internal module or already-indexed package),
    KNOWN (ecosystem registry, Python stdlib, or C++ language headers),
    EXTERNAL (needs provider indexing or websearch). EXTERNAL roots
    get queued for auto-index discovery.

    Stage 3: websearch — resolve EXTERNAL roots via web search.
    Only when websearch policy != "never". Lane decisions + findings
    persisted per import root.

    Stage 4: graph — build dependency edges between symbols
    (calls, imports) plus dependency tree hash for change detection.

    Stage 5: summarize — LLM summarize per symbol (gateway,
    rate-limited, model stack). Deferred ledger: symbols that fail
    keep structural records. Embedding per symbol (gateway embed)
    -> vec0 row.

    Stage 6: GC — remove symbols no longer present (source deleted/
    renamed). KV + FTS + vec rows deleted together.

    Stage 7: persist bookkeeping:
      * upsert_package() -> packages table row
      * set("symbol", pkg:...:imports) -> import verdicts
        (auto-index reads these without re-parsing; `pkg:` prefix
        excludes from GC). Keys are the raw import strings; values
        are [verdict, target] lists like ["EXTERNAL", "numpy"].
      * set("symbol", pkg:...:dep_tree_hash) -> change detection
      * _persist_deferred() -> deferred symbol ledger (empty = delete)
      * set_completed(...) -> completion marker

    All symbol writes (steps 5-7) happen inside SQLite transactions
    so no symbol is half-searchable if the process dies mid-write.
    """
    # Stage 1: parse
    parse_results = self._parse_stage()
    # Stage 2: import gate — classify every import root
    gate = self._gate_stage(parse_results)
    # Stage 3: websearch lane for unresolvable externals. The side
    # record seeds only bare-root fallback digests: per-API digests
    # live in the global TTL cache and are re-read there every run, so
    # an expired per-API record can never resurrect through the
    # per-package snapshot.
    self._websearch_findings = {
        key: digest for key, digest in (self._store.get(
            "symbol", f"pkg:{self._package.package_id}:websearch_findings") or {}
                                       ).items() if "|" not in key
    }
    self._websearch_stage()
    # Stage 4: build symbol graph (overloads disambiguated package-wide)
    graph = self._graph_stage(parse_results)
    # Stage 5: summarize symbols in topological order
    stats = self._summarize_stage(parse_results, graph)
    # Stage 6: GC prune — remove stale symbols (source deleted/renamed)
    removed = self._gc_stage(graph)
    # Stage 7: persist bookkeeping
    self._store.upsert_package(self._package)
    dep_tree_hash = graph.dependency_tree_hash()
    self._store.set("symbol", f"pkg:{self._package.package_id}:dep_tree_hash",
                    {"hash": dep_tree_hash})
    # Package-level import verdicts: the CLI's auto-index reads these
    # to discover recursive indexing targets without re-parsing. Keys
    # are the raw import strings; bookkeeping records are excluded
    # from GC by the `pkg:` prefix. Persisted *before* the completion
    # marker so a crashed run's partial verdicts survive for retries.
    self._store.set("symbol", f"pkg:{self._package.package_id}:imports", {
        raw: list(verdict) for raw, verdict in gate.mapping.items()
    })
    # Deferred-ledger bookkeeping: persist what failed this run so the
    # next one repairs it (empty ledger deletes the previous record).
    self._persist_deferred()
    self._store.set_completed(
        f"package:{self._package.package_id}:{self._package.version}")
    stats.update({
        "removed_stale": removed,
        "dep_tree_hash": dep_tree_hash,
        "import_mapping": dict(gate.mapping),
        # 6.5: per-import-root usage surface (distinct APIs / call sites
        # / consumer symbols), computed pre-gate from the parse alone.
        "usage_surface": self._usage,
        # C++ declaration attribution: call edges carrying
        # libclang declaration evidence (declared_path/declared_file),
        # and how many of those attributed to an external lane root
        # through the reverse include index (0 for Python runs and for
        # C++ without libclang).
        "cpp_declared_edges": self.cpp_declared_edges,
        "cpp_attributed_calls": self.cpp_attributed_calls,
        # 6.6: lane decisions + web I/O spent this run. The per-API
        # counters are additive: cache hits (global TTL hits that skipped
        # both search and summary), summaries (fresh LLM summaries
        # persisted globally), not-found markers, and APIs skipped by
        # the run-wide search budget.
        "websearch_lanes": dict(self._websearch_lanes),
        "websearch_calls": self.websearch_calls,
        "websearch_cache_hits": self.websearch_cache_hits,
        "websearch_summaries": self.websearch_summaries,
        "websearch_not_found": self.websearch_not_found,
        "websearch_budget_skipped": self.websearch_budget_skipped,
        "websearch_findings": dict(self._websearch_findings),
        "deferred_symbols": self._deferred_count(),
        # Parse-health signal: files that failed to parse OR parsed to
        # zero symbols (tree-sitter ERROR nodes), so empty results can
        # never be silently conflated with clean parses.
        "parse_errors": dict(self.parse_errors),
        # Separate parse exceptions (actual crashes) from zero-symbol
        # files (parsed but empty) so the scorer can distinguish them.
        "parse_exceptions": dict(self.parse_exceptions),
        "zero_symbol_files": dict(self.zero_symbol_files),
        # Tally events: `(reason, detail)` pairs for every
        # compile-db -> heuristic degradation this run recorded, plus the
        # winning flag source ("discovered:…", "generated:…", "heuristic",
        # "off") so the run summary states where flags came from.
        "compile_db_fallbacks": list(self.compile_db_fallbacks),
        "flag_source": self._flag_source,
    })
    _LOG.info("Indexed %s: %s symbols, %s llm calls, %s fresh skips, "
              "%s deferred", self._package.package_id, stats["symbols"],
              stats["llm_calls"], stats["skipped_fresh"], stats["deferred_symbols"])
    return stats

  def _probed_system_include_dirs(self):
    """Case-2 system dirs from the session's backend, or ``None``.

    The probe (``<driver> -E -xc++ -v``) asks the toolchain itself for
    its include search path; the result is memoized on the backend. No
    session/backend, or no compiler driver on the host → ``None``: the
    gate then falls back to the adapter's compiler-internal name set
    (the documented degradation contract).
    """
    if self._clang_session is None:
      return None
    try:
      dirs = self._clang_session.backend.system_include_dirs()
    except Exception:
      return None
    return dirs or None

  def _record_flag_degradation(self, reason, detail):
    """One compile-db → heuristic degradation (a tally event).

    Appended to `compile_db_fallbacks` (surfaced via run stats) and
    warned at point of occurrence, so the run log says *why* a
    package got heuristic flags without flipping the exit code.
    """
    self.compile_db_fallbacks.append((reason, detail))
    _LOG.warning("Compile-db fallback[%s] for %s: %s", reason, self._package.package_id,
                 detail)

  def _flag_groups_for(self, package_root):
    """Resolved flag_groups for one package, or ``None`` (heuristic).

    Resolved once per run and cached. Every resolution failure —
    missing tool, configure crash, unusable DB — is soft (the resolver
    returns ``None``) and the heuristic wrapper flags stay in charge,
    exactly as before this feature. The configured mode strings come
    from `config.py` (`compile_commands`: "auto"/"off"/path).
    """
    if self._flag_source is not None:
      return self._flag_groups
    mode = self._compile_commands or "auto"
    if mode == "off":
      self._flag_source = "off"
      return None
    entries, source = resolve_flag_source(
        package_root,
        mode=mode,
        on_degradation=self._record_flag_degradation,
        timeout_s=(self._compile_db_timeout_s if self._compile_db_timeout_s is not None
                   else DEFAULT_GENERATE_TIMEOUT_S),
        max_groups=(self._compile_db_max_groups
                    if self._compile_db_max_groups is not None else DEFAULT_MAX_GROUPS),
        generate=None)
    if entries is None:
      self._flag_source = "heuristic"
      _LOG.info("Compile-db unavailable for %s: heuristic flags", package_root)
      return None
    self._flag_source = source
    self._flag_groups = build_flag_groups(
        entries,
        package_root,
        max_groups=(self._compile_db_max_groups
                    if self._compile_db_max_groups is not None else DEFAULT_MAX_GROUPS),
        on_degradation=self._record_flag_degradation)
    _LOG.info("Compile-db %s for %s", source, package_root)
    return self._flag_groups

  def _session_parse(self):
    """One isolated clang parse over the whole workspace; outcome|None.

    The package parse runs in a freshly spawned child (see
    parsing/executor.py): the parent never loads libclang. The injected
    ``clang_session`` stays the clang-capability flag and the
    system-include probe source; the actual parse is delegated. On
    executor failure (crash/exception/hang) the run raises — C++ has no
    structural fallback to degrade into.
    """
    package = self._package
    if package.language != "cpp":
      return None
    cpp_files = [
        rel for rel, full in _walk_source_files(self._workspace)
        if get_adapter(rel) is cpp_adapter.CppAdapter
    ]
    if not cpp_files:
      return None
    # _parse_stage hard-fails before this helper can run without a
    # session; the guard keeps the helper total for direct callers.
    if self._clang_session is None:
      return None
    workspace = os.path.realpath(self._workspace)
    flag_groups = self._flag_groups_for(workspace)
    request = ParseRequest(
        package_root=workspace,
        files=cpp_files,
        texts_by_rel=None,
        cache_dir=self._session_cache_dir,
        flag_groups=flag_groups,
        # DB flags parse under the cdb-v1 cache schema so a future
        # flag-semantics bump invalidates only those caches (heuristic
        # keys stay byte-identical, warm caches keep hitting).
        flags_schema="cdb-v1" if flag_groups is not None else None,
    )
    try:
      reply = ParseExecutor(idle_timeout_s=self._parse_idle_timeout_s).run(request)
    except Exception as exc:
      raise IndexingError(f"Parse executor failed for {self._package.package_id}: "
                          f"{exc} — C++ indexing has no structural fallback to degrade "
                          "into") from exc
    if reply.failure is not None:
      raise IndexingError(
          f"Isolated parse failed for {self._package.package_id}: "
          f"{reply.failure.reason} ({reply.failure.detail}) — C++ indexing "
          "has no structural fallback to degrade into")
    # The child's outcome is already the record the pipeline consumes
    # (symbols, resolve_events, imports_by_file, tus_parsed); downstream
    # stages are unchanged, and the per-file rescue ladder keeps
    # existing untouched for clang-down environments.
    return reply.outcome

  def _run_parse(self, request):
    """Run one ParseRequest; pool when wired, else a one-shot child.

    Both paths watch the same idle watchdog: a silent child dies at
    ``parse_idle_timeout_s`` of no heartbeats regardless of which
    runner owns it.
    """
    if self._parse_pool is not None:
      return self._parse_pool.run(request)
    return ParseExecutor(idle_timeout_s=self._parse_idle_timeout_s).run(request)

  def _rescue_parse(self, target, content, package_root=None):
    """Single-file rescue through the spawned child; ParseResult|None.

    Signature matches the adapters' ``rescue_fn`` hook (the adapter
    resolves ``target`` to an absolute path; the child re-derives the
    package-root-relative name via realpath, so either form works).
    ``None`` (clang down, child crash/hang, or every parse fatal)
    degrades to the structural result — the adapters' documented
    fallback contract.

    Symbols are filtered to the target file: the session walk
    attributes each cursor by its defining ``location.file``, so the
    outcome also carries the closure's headers — whereas the old
    per-file wrapper parse over-attributed them to the rescue target.
    Resolve events from a rescue parse are dropped: the package-level
    session pass already produced the run's verdict evidence, and the
    old per-file backend never fed the run's event ledger either.
    """
    real_root = os.path.realpath(package_root or os.path.dirname(target))
    rel = os.path.relpath(target, real_root).replace(os.sep, "/")
    flag_groups = self._flag_groups_for(real_root)
    request = ParseRequest(package_root=real_root,
                           files=[rel],
                           texts_by_rel={rel: content},
                           cache_dir=self._session_cache_dir,
                           flag_groups=flag_groups,
                           flags_schema="cdb-v1" if flag_groups is not None else None)
    reply = self._run_parse(request)
    if reply.failure is not None:
      return None
    outcome = reply.outcome
    symbols = [s for s in outcome.symbols if s.relative_path == rel]
    if not symbols:
      return None
    imports = outcome.imports_by_file.get(rel) or ()
    return ParseResult(
        symbols=symbols,
        module_imports=ModuleImports.build(
            imports={
                "cpp_system": [r for r in imports if r.startswith("<")],
                "cpp_local": [r[1:-1] for r in imports if not r.startswith("<")],
            }),
        module_header=None,
        backend="libclang")

  def _parse_stage(self):
    """Parse every dispatchable file; errors skip with a warning.

    Stage 1 of the pipeline. Produces one ParseResult per source file
    containing ExtractedSymbol records and ModuleImports.

    C++ packages hard-require the clang session: without it the stage
    raises (install the indexer extra) — attribution needs real
    declaration evidence, and structural spelling-only parsing cannot
    provide it. With it, the single covering pass replaces
    O(files x closure) per-file parses; the per-file ladder stays as
    the fallback for any file the session could not cover.

    Parse flow per file:

      source_bytes (open in binary) -> utf-8 decode (replace errors)
      -> adapter_cls.parse(full, source_text) -> ParseResult
        - symbols: ExtractedSymbol per definition (name, qualified_name,
          kind, signature, parameters, line spans, ast_hash)
        - module_imports: raw import/include strings from the file header
        - module_header: comments/docstrings at top of file

    Non-source files (manifests, docs) are skipped silently — they are
    not parse targets.

    Failure handling:
      - Decode/read errors: logged, file skipped, continue
      - Adapter exceptions: logged, file skipped, continue
      - Session-derived imports keep bracket spellings (<...> for
        system includes, "..." for local) so the gate can distinguish
        them later
      - Symbols are keyed by relative path (posix separators) so they
        match the gate's import roots
    """
    if self._package.language == "cpp" and self._clang_session is None:
      raise IndexingError(
          "C++ indexing requires libclang-ng: "
          "install the indexer extra (pip install 'ai-librarian[index]') "
          f"— package {self._package.package_id} cannot be parsed")
    results = {}
    parsed = 0
    parse_exceptions = {}
    zero_symbol_files = {}
    session = self._session_parse()
    by_rel = {}
    if session is not None:
      for symbol in session.symbols:
        by_rel.setdefault(symbol.relative_path, []).append(symbol)
    for rel, full in _walk_source_files(self._workspace):
      adapter_cls = get_adapter(rel)
      if adapter_cls is None:
        continue  # non-source files (manifests, docs) are not errors
      try:
        with open(full, "rb") as handle:
          source_bytes = handle.read()
        source_text = source_bytes.decode("utf-8", errors="replace")
        if session is not None and rel in by_rel:
          # Session-derived imports keep the written bracket spellings;
          # the adapter's cpp_local convention strips the quotes, so
          # the gate sees identical raw strings either way.
          raws = session.imports_by_file.get(rel, ())
          result = ParseResult(
              symbols=list(by_rel[rel]),
              module_imports=ModuleImports.build(
                  imports={
                      "cpp_system": [r for r in raws if r.startswith("<")],
                      "cpp_local": [r[1:-1] for r in raws if not r.startswith("<")],
                  }),
              module_header=None,
              backend="clang-session")
        else:
          adapter = adapter_cls(rescue_fn=self._rescue_parse)
          result = adapter.extract_file(rel, source_text, package_root=self._workspace)
      except Exception as error:  # parse failure never kills the run
        parse_exceptions[rel] = str(error)
        _LOG.warning("Parse failed for %s: %s", rel, error)
        continue
      if not result.symbols and result.module_imports is not None:
        # A parsed-but-empty result on a non-trivial file is how
        # structural parse degradation surfaces (the whole file
        # devolves into one error node); never silently zero-symbol.
        empty_note = ("Parsed but produced no symbols (possible "
                      "unparsable region); see parse_health")
        zero_symbol_files[rel] = empty_note
        _LOG.warning("Parse produced no symbols for %s: %s", rel, empty_note)
      results[rel] = result
      self._file_texts[rel] = source_text
      self._store.set(
          "filestamp", f"{self._package.package_id}:{rel}", {
              **_file_stamp(full),
              "content_hash":
                  "sha256:" + hashlib.sha256(source_bytes).hexdigest(),
          })
      parsed += 1
    self.parse_errors = dict(parse_exceptions, **zero_symbol_files)
    self.parse_exceptions = parse_exceptions
    self.zero_symbol_files = zero_symbol_files
    self._resolve_events = session.resolve_events if session else []
    _LOG.info("Parsed %s files (%s session TUs)", parsed,
              session.tus_parsed if session else "no")
    return results

  def _gate_stage(self, parse_results):
    indexed_names = []
    for record in self._store.scan("package"):
      name = record.get("root_folder_name") or ""
      if name:
        indexed_names.append(name)
    package = self._package
    local_modules = self._local_modules(parse_results, package)
    gate = ImportGate(
        indexed_names,
        system_include_dirs=self._probed_system_include_dirs(),
    )
    externals = []
    unresolvables = []
    adapters = {language: adapter_for_language(language) for language in languages()}
    for rel, result in sorted(parse_results.items()):
      imports = result.module_imports
      # Iterate the emitting adapter's declared groups, not per-language
      # field names: a new language plugs in by declaring its groups and
      # hooks — this stage never learns a new field name.
      for language, adapter_cls in adapters.items():
        if language != package.language:
          continue
        for group in adapter_cls.IMPORT_GROUPS:
          for raw in imports.imports.get(group, ()):
            verdict = gate.classify(raw, language, local_modules)
            if verdict[0] != IMPORT_EXTERNAL:
              continue
            # File-relative import grammars (C++ quoted includes
            # resolve against the including file's directory first)
            # are invisible to the workspace-root anchor ladder: the
            # same spelling can resolve from one directory and not
            # another. Resolution is per including file, so it must
            # bypass the classify cache; a hit re-keys the verdict
            # under the resolved path's anchor. First resolution
            # wins for a spelling included from several directories.
            resolved = adapter_cls.resolve_file_relative(raw, rel)
            # File-relative resolution only counts when the resolved
            # path is actually a parsed file in this package — a bare
            # spelling of a truly missing header must still surface
            # as EXTERNAL.
            if resolved is not None and resolved in parse_results:
              gate.mapping[f"{language}:{raw}"] = (
                  IMPORT_INTERNAL,
                  None,
              )
              continue
            if any(
                _resolve_external_source(root, self._source_lookup_paths) is None
                for root in adapter_cls.import_roots(raw)):
              # No local source anywhere under the lookup paths: a
              # distinct verdict so the CLI's discovery pass
              # (EXTERNAL-only) skips it. The lane decision (reindex vs
              # websearch vs fail) is the gate stage's job, driven by
              # policy — never a guess.
              gate.mapping[f"{language}:{raw}"] = (
                  IMPORT_EXTERNAL_UNRESOLVABLE,
                  raw,
              )
              unresolvables.append((rel, raw))
            else:
              externals.append((rel, raw))
    if externals or unresolvables:
      # Verdicts are persisted even on the failure path: the CLI's
      # auto-index reads them to discover which providers to index
      # before retrying this package. EXTERNAL_UNRESOLVABLE entries are
      # persisted too — the websearch lane reads them on the retry.
      self._store.set("symbol", f"pkg:{package.package_id}:imports", {
          raw: list(verdict) for raw, verdict in gate.mapping.items()
      })
    if externals:
      # Resolvable externals always fail first (deps-first invariant):
      # their providers must be indexed before this consumer. Under
      # policy=fallback, packages whose externals are ALL unresolvable
      # may proceed through the websearch lane.
      raise MissingDependenciesError(
          f"Unresolved external dependencies in {package.package_id}: "
          f"{externals} — index the providing packages first or extend the "
          "known-ecosystem registry")
    # C++ attribution: usage surface is computed AFTER the gate
    # verdicts exist, because declaration evidence resolves through the
    # reverse include index (declared file -> lane root of the spelling
    # that pulled it in). Pure-Python runs compute the same surface as
    # before (no declared files exist). The index is built purely from
    # parse evidence — the session's resolve events joined with the
    # gate's external/unresolvable verdict map (keys are
    # ``{language}:{raw}``; the gate classified every external, so its
    # raw spelling -> lane root covers the spellings the session
    # resolved).
    spelling_roots = {}
    if package.language == "cpp":
      for key, verdict in gate.mapping.items():
        _lang, sep, raw = key.partition(":")
        if sep and verdict[0] in (IMPORT_EXTERNAL, IMPORT_EXTERNAL_UNRESOLVABLE):
          spelling_roots[raw] = self._lane_root(raw, package.language)
    self._declared_roots_by_file = build_reverse_index(self._resolve_events or (),
                                                       spelling_roots)
    declared_root_for_file = (self._declared_roots_by_file.get
                              if self._declared_roots_by_file else None)
    self._usage = aggregate_usage(parse_results, declared_root_for_file)
    # Deliberately spelling-path-aware: an edge counts as declared when
    # it carries evidence; it counts as attributed when the declaration
    # resolved through the index AND the edge took the declaration path
    # (a package-internal declaration drops, not spelling-falls-back).
    self.cpp_declared_edges = 0
    self.cpp_attributed_calls = 0
    for result in parse_results.values():
      for symbol in result.symbols:
        for edge in symbol.calls or ():
          if edge.declared_file is None:
            continue
          self.cpp_declared_edges += 1
          if declared_root_for_file is not None and (self._declared_roots_by_file.get(
              edge.declared_file) is not None):
            self.cpp_attributed_calls += 1
    if unresolvables:
      policy = self._websearch_policy()
      if policy == "never":
        raise MissingDependenciesError(
            f"Unresolvable external dependencies in {package.package_id} "
            f"(no local source, websearch policy=never): {unresolvables} "
            "— index the providing packages first")
      # policy=fallback: proceed into the websearch lane. Every
      # unresolvable root is lane "websearch"; the usage surface (pure
      # AST join, already done) decides inside the stage whether the
      # root goes per-API (attributed APIs exist) or to the zero-API
      # root-level fallback.
      lanes = {}
      for _rel, raw in unresolvables:
        root = self._lane_root(raw, package.language)
        lanes[root] = self._lane_for_root(root)
      self._websearch_lanes = lanes
    return gate

  def _websearch_stage(self):
    """Describe unresolvable externals from the web (6.6).

    Lane keys are language-tagged like the gate's verdict map: a bare
    import root for Python, ``cpp:{root}`` for C++ includes. For every
    root in the lane:
    * roots with attributed APIs go per-API: one targeted search per
      used API (capped per root and per run), top hit fetched, docs
      LLM-summarized once into the global TTL cache
      (``websearch:api:{root}:{api}``) — later packages and runs hit
      the cache instead of re-searching and re-summarizing;
    * evidence-free roots keep the root-level search + per-package
      digest (no API to target), seeded from the side record on
      re-index.
    Every failure degrades to a warned skip — the lane never fails a
    run; network weather is not an indexing verdict.
    """
    for root, lane in self._websearch_lanes.items():
      if lane != "websearch":
        continue
      apis = self._usage.get(root, {}).get("apis", [])
      if not apis:
        # Zero-API fallback (evidence-free roots): today's root-level
        # search + per-package digest, no LLM summary — the excerpt
        # describes a root, not one API.
        if root in self._websearch_findings:
          _LOG.info("Websearch lane reusing cached findings for %s", root)
          continue
        # The lane key's language prefix routes the query template to
        # the owning adapter (bare root for Python, "cpp:"-prefixed
        # include root for C++)
        adapter = adapter_for_language(self._lane_language(root))
        query = adapter.search_query(root, apis)
        digest = self._web_search_call(root, query, apis)
        if digest is None:
          continue
        self._websearch_findings[root] = digest
        _LOG.info("Websearch lane documented %s (root-level)", root)
        continue
      # Per-API lane: cache first, then budget, then search+summarize.
      max_apis = min((self._websearch_config or {}).get("max_unknown_apis", 8),
                     (self._websearch_config or {}).get("max_searches_per_root", 5))
      adapter = adapter_for_language(self._lane_language(root))
      for api_name in apis[:max_apis]:
        digest = self._cached_api_digest(root, api_name)
        if digest is not None:
          self._websearch_findings[f"{root}|{api_name}"] = digest
          self.websearch_cache_hits += 1
          continue
        if not self._ensure_search_budget(root, api_name):
          continue
        self._searches_this_run += 1
        query = adapter.search_api_query(root, api_name)
        digest = self._search_fetch_summarize(root, api_name, query)
        if digest is None:
          continue  # LLM failure (or no searcher): nothing to show
        self._websearch_findings[f"{root}|{api_name}"] = digest
    self._store.set("symbol", f"pkg:{self._package.package_id}:websearch_findings",
                    self._websearch_findings)

  @staticmethod
  def _api_cache_key(root, api_name):
    """Global per-API cache key: ``websearch:api:{root}:{api}``."""
    return f"websearch:api:{root}:{api_name}"

  def _cached_api_digest(self, root, api_name):
    """TTL-aware read of the global per-API record; None on miss/expiry.

    A fresh digest *or* a fresh not-found marker is returned (the
    caller treats both as "skip the search"); an expired record is
    deleted and reported as a miss. ``cache_ttl_s`` 0 = never expire.
    """
    key = self._api_cache_key(root, api_name)
    record = self._store.get("symbol", key)
    if record is None:
      return None
    ttl = (self._websearch_config or {}).get("cache_ttl_s", 0)
    if ttl > 0 and (_now() - record.get("ts", 0)) > ttl:
      self._store.delete("symbol", key)
      _LOG.info("websearch lane: cache expired for %s", key)
      return None
    return record

  def _search_fetch_summarize(self, root, api_name, query):
    """One per-API websearch cycle; digest or None (nothing kept).

    Degradation contract (the lane never fails a run): no searcher
    configured, search error, or LLM summary failure returns None with
    a warning. Empty results persist a TTL-bearing not-found marker
    (skips re-searching an API with genuinely no docs) and return the
    marker digest; fetch failure degrades to an excerpt-less digest;
    a GatewayError or empty summary persists nothing so "summary
    present" always means "LLM verified".
    """
    if self._web_searcher is None or self._fetch_url_fn is None:
      _LOG.warning("Websearch lane has no searcher configured; skipping %s", root)
      return None
    if self._search_rate_limiter is not None:
      self._search_rate_limiter.acquire()
    self.websearch_calls += 1
    try:
      results = self._web_searcher.search(query, max_results=5)
    except Exception as error:
      _LOG.warning("Websearch lane search failed for %s (%s): %s", root, api_name,
                   error)
      return None
    if not results:
      _LOG.info("websearch lane: no results for %s (%s) — not-found marker", api_name,
                root)
      self.websearch_not_found += 1
      marker = {
          "query": query,
          "title": "",
          "url": "",
          "excerpt": "",
          "summary": "",
          "api_name": api_name,
          "root": root,
          "ts": _now(),
      }
      self._store.set("symbol", self._api_cache_key(root, api_name), marker)
      return marker
    top = results[0]
    url = top.get("url") or ""
    excerpt = ""
    if url:
      try:
        excerpt = (self._fetch_url_fn(url) or "")[:self._fetch_max_chars()]
      except Exception as error:
        _LOG.warning("Websearch lane fetch failed for %s (%s): %s", root, url, error)
    summary = self._summarize_external_api(api_name, root, excerpt)
    if not summary:
      # Decision: don't persist on LLM failure — a failed summary next
      # to a fresh excerpt would present a stale-looking summary as
      # authoritative. The next run re-searches and re-summarizes.
      return None
    self.websearch_summaries += 1
    digest = {
        "query": query,
        "title": top.get("title") or "",
        "url": url,
        "excerpt": excerpt,
        "summary": summary,
        "api_name": api_name,
        "root": root,
        "ts": _now(),
    }
    self._store.set("symbol", self._api_cache_key(root, api_name), digest)
    return digest

  def _summarize_external_api(self, api_name, root, excerpt):
    """LLM summary of one external API's fetched docs; '' on failure."""
    try:
      raw = self._gateway.chat_json(
          system=prompts.EXTERNAL_API_SUMMARY_SYSTEM,
          prompt=prompts.EXTERNAL_API_SUMMARY_PROMPT.format(api_name=api_name,
                                                            root=root,
                                                            excerpt=excerpt or
                                                            "(no docs found)",
                                                            api_summary_budget=200),
          validate=_validate_api_summary,
      )
    except GatewayError as error:
      _LOG.warning("websearch lane: api summary failed for %s (%s): %s", api_name, root,
                   error)
      return ""
    return (raw.get("summary") or "").strip()

  def _ensure_search_budget(self, root, api_name):
    """Run-wide budget gate; True when the caller may search.

    Returns False (with a warned tally) once ``max_searches_per_package``
    fresh searches have been spent this run. Budget exhaustion is NOT a
    not-found outcome — no marker is persisted for skipped APIs, so the
    next run retries them.
    """
    cap = (self._websearch_config or {}).get("max_searches_per_package", 20)
    if self._searches_this_run < cap:
      return True
    _LOG.warning("websearch lane: search budget exhausted (%s) — skipping %s (%s)", cap,
                 root, api_name)
    self.websearch_budget_skipped += 1
    return False

  def _fetch_max_chars(self):
    """Per-API excerpt budget; the config's fetch cap (2000 fallback)."""
    return (self._websearch_config or {}).get("fetch_max_chars", 2000)

  def _web_search_call(self, root, query, apis):
    """One root-level search + top-hit fetch; returns the digest or None.

    Zero-API fallback path (evidence-free roots). Degradation contract:
    any failure (no searcher configured, search error, empty results,
    fetch error) logs a warning and returns None — the run proceeds
    with lower-confidence summaries.
    """
    if self._web_searcher is None or self._fetch_url_fn is None:
      _LOG.warning("Websearch lane has no searcher configured; skipping %s", root)
      return None
    self.websearch_calls += 1
    try:
      results = self._web_searcher.search(query, max_results=5)
    except Exception as error:
      _LOG.warning("Websearch lane search failed for %s: %s", root, error)
      return None
    if not results:
      _LOG.warning("Websearch lane found no results for %s", root)
      return None
    top = results[0]
    url = top.get("url") or ""
    excerpt = ""
    if url:
      try:
        excerpt = self._fetch_url_fn(url)[:2000]
      except Exception as error:
        _LOG.warning("Websearch lane fetch failed for %s (%s): %s", root, url, error)
    return {
        "query": query,
        "apis": apis,
        "title": top.get("title") or "",
        "url": url,
        "excerpt": excerpt,
    }

  def _websearch_policy(self):
    """Resolved policy for this run: config value, defaulting to never."""
    if self._websearch_config is None:
      return "never"
    return self._websearch_config["policy"]

  @staticmethod
  def _lane_root(raw_import, language):
    """Language-tagged lane key for one unresolvable raw import.

    Delegates to the language's ``lane_key`` hook (bare dotted root
    for Python, ``"cpp:"-prefixed include root for C++); never empty
    for an unresolvable import: single-segment bracket includes carry
    no resolution anchor, so the gate cannot mark them
    EXTERNAL_UNRESOLVABLE in the first place.
    """
    adapter = adapter_for_language(language)
    return adapter.lane_key(raw_import)

  @staticmethod
  def _lane_language(root):
    """Inverse of `_lane_root`: the language tag encoded in a lane key.

    The only lane-key *decoder* in the codebase: matches the ``"cpp:"``
    lane-key prefix convention declared by the C++ adapter's
    ``lane_key`` hook. Adding a language with a distinct lane-key
    prefix means extending this one mapping — every lane consumer
    (search, web context) keeps asking this hook.
    """
    if root.startswith("cpp:"):
      return "cpp"
    return "python"

  def _lane_for_root(self, root):
    """Websearch lane for one unresolvable import root.

    Every unresolvable root goes to the websearch lane; the per-API
    loop caps the searched APIs per root (``max_unknown_apis`` ∩
    ``max_searches_per_root``), so heavy roots get their top-N APIs
    described per-API instead of being queued for a full reindex
    (which would misdescribe a whole-package dependency and could not
    even see the APIs). Light usage needs no lane distinction at all.
    """
    if self._websearch_config is None:
      return "fail"
    return "websearch"

  @staticmethod
  def _local_modules(parse_results, package):
    """Top-level importable names inside this package.

    Sibling files at the package root (``import mod_a``) and nested
    packages (``import sub.thing``) are intra-package wiring; the gate
    must never flag them EXTERNAL. Derived from the parse, so both
    whole-package layouts (``pkg/mod.py`` with ``import pkg.mod``) and
    flat root layouts (``mod.py`` with ``import mod``) resolve.
    """
    modules = set()
    adapter_by_language = {}
    for rel in parse_results:
      adapter_cls = get_adapter(rel)
      if adapter_cls is None:
        continue  # non-source extensions never contribute anchors
      language_hook = adapter_by_language.get(adapter_cls.LANGUAGE_NAME)
      if language_hook is None:
        language_hook = adapter_cls.local_module_names
        adapter_by_language[adapter_cls.LANGUAGE_NAME] = language_hook
      modules.update(language_hook(rel, package.name))
    # The package's own root name is importable from within it (a
    # sibling module may import ``<name>.other_module`` from a *flat*
    # layout where the workspace root IS the package).
    modules.add(package.name)
    modules.add(_normalized(package.name))
    return modules

  def _graph_stage(self, parse_results):
    graph = SymbolGraph()
    # Overload collisions (same qualified_name, same bare id) must be
    # split before graph build: downstream validation rejects
    # duplicate ids with different content, and everything after
    # this point (summaries, edges, persisted records) reads
    # graph.symbols. The bare id survives on the primary overload,
    # so statically resolved call edges stay correct.
    #
    # Disambiguation is package-wide, not per-file: C++ headers split
    # one logical entity across files (declaration in x.h, definition
    # in y.h share a qualified name), which per-file numbering would
    # leave as duplicate ids. Python is unaffected — module-prefixed
    # qualified names never collide across files.
    all_symbols = []
    for result in parse_results.values():
      all_symbols.extend(result.symbols)
    graph.add_symbols(disambiguate_overloads(all_symbols))
    return graph

  def _summarize_stage(self, parse_results, graph):
    self._graph_symbols = graph.symbols
    # Module-scope context per file (imports/bindings/using/globals)
    # for the summary prompts and the summary freshness hash.
    self._module_headers = {
        rel: result.module_header
        for rel, result in parse_results.items()
        if result.module_header
    }
    levels = graph.topological_levels()
    clusters = graph.sccs()
    items = self._build_work_items(graph, levels, clusters)
    self._probe_embedding_dimension()
    self._rehydrate_deferred()
    self._item_reverse_deps = self._build_reverse_deps(items, graph)
    llm_calls = 0
    skipped = 0
    batched = {}
    for item in items:
      batched.setdefault(item["level"], []).append(item)
    with concurrent.futures.ThreadPoolExecutor(max_workers=self._max_workers) as pool:
      for level in sorted(batched):
        futures = [
            pool.submit(self._process_item, item, graph) for item in batched[level]
        ]
        for future in futures:
          calls, fresh = future.result()
          llm_calls += calls
          skipped += fresh
      # Repair rounds: retry deferred items until a round stops making
      # progress. Repairing an item un-blocks its cascade consumers, so
      # one healed item can unlock several; transient failures heal
      # here, permanent ones stay deferred for the next run.
      stuck = set()
      for _round in range(self._deferred_retry_rounds):
        pending = [
            item for item in items
            if any(member in self._deferred_members() for member in item["members"]) and
            tuple(item["members"]) not in stuck
        ]
        if not pending:
          break
        # Circuit breaker (N-11): an item that fails again with the
        # same last_error it already carried is deterministically
        # failing — re-submitting it burns a chat round-trip every
        # round (worse: an embed-deferred item whose chat succeeds
        # counts as "progress" forever). Record it as stuck and skip it
        # for the rest of this run; the next run retries it.
        before = {
            tuple(item["members"]): self._deferred_error_signature(item["members"])
            for item in pending
        }
        progressed = 0
        for level in sorted({item["level"] for item in pending}):
          futures = [
              pool.submit(self._process_item, item, graph)
              for item in pending
              if item["level"] == level
          ]
          for future in futures:
            calls, _fresh = future.result()
            llm_calls += calls
            progressed += calls
        for key, signature in before.items():
          if signature is None:
            continue  # healed this round
          now = self._deferred_error_signature(list(key))
          if now != signature:
            continue  # the failure changed: keep retrying
          if now[0].startswith("cascade:"):
            continue  # stuck upstream is not the item's own defect
          stuck.add(key)
        if not progressed:
          break
    return {
        "symbols": len(graph.symbols),
        "llm_calls": llm_calls,
        "skipped_fresh": skipped,
        "deferred_symbols": self._deferred_count(),
    }

  def _build_reverse_deps(self, items, graph):
    """member id -> items consuming it (static edges + containment).

    The cascade skip consults this map: when any dependency item is
    deferred, the consumer is deferred too — summarizing it now would
    bake "(no summary yet)" placeholders into its prompt and index.
    """
    reverse = {}
    for item in items:
      dep_ids = set(self._static_dependencies(item["members"], graph))
      dep_ids.update(item.get("methods", ()))
      for dep_id in dep_ids:
        reverse.setdefault(dep_id, []).append(item)
    return reverse

  def _deferred_members(self):
    """Set of member ids currently sitting in the deferred ledger."""
    with self._deferred_lock:
      return {
          member for entry in self._deferred.values() for member in entry["members"]
      }

  def _deferred_count(self):
    return len(self._deferred_members())

  def _deferred_mark(self, members, reason, error):
    key = tuple(members)
    with self._deferred_lock:
      existing = self._deferred.get(key)
      self._deferred[key] = {
          "members": list(key),
          "reason": reason,
          "attempts": (existing["attempts"] if existing else 0) + 1,
          "last_error": str(error)[:200],
      }

  def _deferred_clear(self, members):
    with self._deferred_lock:
      self._deferred.pop(tuple(members), None)

  def _deferred_lookup(self, members):
    """Lock-guarded entry read: the ledger is mutated by worker threads."""
    with self._deferred_lock:
      return self._deferred.get(tuple(members))

  def _rehydrate_deferred(self):
    """Seed the ledger from the previous run's side record."""
    stored = self._store.get("symbol", f"pkg:{self._package.package_id}:deferred") or {}
    with self._deferred_lock:
      self._deferred = {}
      for key, entry in stored.items():
        members = tuple(key.split(","))
        self._deferred[members] = {
            "members": list(members),
            "reason": entry.get("reason", "llm"),
            "attempts": int(entry.get("attempts", 0)),
            "last_error": entry.get("last_error"),
        }

  def _deferred_error_signature(self, members):
    """Error text of the ledger entry for an item, or None.

    Identifies the item's current failure: two rounds failing with the
    identical `last_error` is no progress (the repair loop's circuit
    breaker); a changed error means the failure moved, which is not
    necessarily progress but is worth retrying.
    """
    entry = self._deferred_lookup(members)
    if entry is None:
      return None
    return (entry["reason"], entry["last_error"])

  def _persist_deferred(self):
    """Write (or clear) the package's deferred side record."""
    with self._deferred_lock:
      entries = {",".join(entry["members"]): entry for entry in self._deferred.values()}
    key = f"pkg:{self._package.package_id}:deferred"
    if not entries:
      self._store.delete("symbol", key)
      return
    self._store.set("symbol", key, entries)

  def _probe_embedding_dimension(self):
    """One probe call pins the transport's vector dimension.

    The store's vector table has a fixed width; a transport whose
    output does not match the configured dimension would corrupt every
    row, so the mismatch fails the run before any upsert.
    """
    expected = self._gateway.profile.embedding_dimension
    probe = self._gateway.embed("ai-librarian:dimension-probe")
    if len(probe) != expected:
      raise IndexingError(
          f"Embedding dimension mismatch: transport produced {len(probe)} "
          f"dimensions but the profile expects {expected} — fix the "
          "[llm.*.embedding] dimension or switch the model, then reindex")
    return expected

  def _build_work_items(self, graph, levels, clusters):
    """Ordered work items: cluster calls, then class calls.

    A class inside a multi-symbol SCC is summarized by that cluster's
    call and must not get its own item (no double-processing). Classes
    outside clusters become class items forced *after* their methods'
    level (containment ordering, not a graph edge).
    """
    class_ids = {
        symbol_id for symbol_id, symbol in graph.symbols.items()
        if symbol.kind in ("class", "struct")
    }
    items = []
    covered = set()
    for cluster in clusters:
      members = list(cluster)
      if all(member in class_ids for member in members):
        continue  # pure-class clusters become class items below
      covered.update(members)
      items.append({
          "kind": "cluster",
          "members": members,
          "level": min(levels[member] for member in members),
      })
    containment = {}
    for method_id, class_id in graph.containment_pairs():
      containment.setdefault(class_id, []).append(method_id)
    for class_id in sorted(class_ids):
      if class_id in covered:
        continue
      method_levels = [
          levels[member] for member in containment.get(class_id, []) if member in levels
      ]
      level = (max(method_levels) + 1) if method_levels else 0
      items.append({
          "kind": "class",
          "members": [class_id],
          "level": level,
          "methods": containment.get(class_id, []),
      })
    return items

  def _process_item(self, item, graph):
    """Failure policy wrapper: defer on LLM errors, never crash.

    A failed item's members land in the deferred ledger instead of
    silently disappearing; the repair rounds and the next run retry
    them, and consumer items cascade-defer until then.
    """
    try:
      return self._process_item_inner(item, graph)
    except _EmbeddingError as error:
      # Chat succeeded, embed failed: the members already persisted
      # structurally inside _upsert_member.
      self._deferred_mark(item["members"], "embed", error)
      _LOG.warning("Embedding failed for %s: %s", item["members"], error)
      return (0, 0)
    except GatewayError as error:
      # Chat never produced a summary: persist the structural rows so
      # the symbols stay text-searchable despite the deferral.
      for member in item["members"]:
        self._persist_structural(
            member, self._build_member_metadata(member, _NO_SUMMARY_ENTRY, graph),
            graph)
      self._deferred_mark(item["members"], "llm", error)
      _LOG.warning("Summarization failed for %s: %s", item["members"], error)
      return (0, 0)
    except Exception as error:  # last resort: the failure policy is
      # defer, never crash — a single item must cost its members a
      # repairable deferral, not the whole package run (observed live:
      # a construction-time ValueError escaped here, failed the
      # futures loop, and lost the in-memory deferred ledger).
      for member in item["members"]:
        self._persist_structural(
            member, self._build_member_metadata(member, _NO_SUMMARY_ENTRY, graph),
            graph)
      self._deferred_mark(item["members"], "unexpected", error)
      _LOG.warning("Unexpected failure for %s: %s", item["members"], error)
      return (0, 0)

  def _process_item_inner(self, item, graph):
    members = item["members"]
    inputs = self._item_inputs(item, graph)
    blocked = self._deferred_members()
    dep_ids = set(self._static_dependencies(members, graph))
    dep_ids.update(item.get("methods", ()))
    for dep_id in sorted(dep_ids):
      if dep_id not in blocked or dep_id in members:
        continue  # intra-item edges cannot block; only foreign deps do
      for member in members:
        self._persist_structural(
            member, self._build_member_metadata(member, _NO_SUMMARY_ENTRY, graph),
            graph)
      self._deferred_mark(members, f"cascade:{dep_id.lstrip(':')}",
                          "upstream dependency deferred")
      return (0, 0)
    if self._item_is_fresh(members, inputs):
      return (0, len(members))
    # Embed-only repair: summaries are hash-fresh and the item sits in
    # the ledger as embed-deferred — skip the chat round-trip and
    # re-embed straight from the stored records.
    marked = self._deferred_lookup(members)
    if marked and marked["reason"] == "embed" and self._summary_is_fresh(
        members, inputs):
      for member in members:
        stored = self._store.get("symbol", member) or {}
        entry = {
            "summary": stored.get("summary") or "",
            "returns_desc": None,
            "parameters_desc": stored.get("parameters_desc") or {},
        }
        self._upsert_member(member, entry, inputs, graph)
      self._deferred_clear(members)
      return (0, 0)
    prompt = self._build_prompt(item, inputs)
    if len(members) == 1:
      member = members[0]
      raw = self._gateway.chat_json(
          prompt,
          system=prompts.SUMMARY_SYSTEM,
          validate=_validate_flat_response(self._max_summary_chars),
      )
      entry = {
          "symbol_id": member,
          "summary": raw["summary"],
          "returns_desc": raw["returns_desc"],
          "parameters_desc": raw.get("parameters_desc") or {},
      }
      self._upsert_member(member, entry, inputs, graph)
      self._deferred_clear(members)
      return (1, 0)
    raw = self._gateway.chat_json(
        prompt,
        system=prompts.SUMMARY_CLUSTER_SYSTEM,
        validate=_validate_cluster_response(members, self._max_summary_chars),
    )
    by_id = {entry["symbol_id"]: entry for entry in raw["symbols"]}
    for member in members:
      self._upsert_member(member, by_id[member], inputs, graph)
    self._deferred_clear(members)
    return (1, len(members))

  # -- freshness ------------------------------------------------------

  def _item_is_fresh(self, members, inputs):
    # A deferred member is never fresh: its summary/vector must be
    # repaired even though its structural record may already exist.
    if any(member in self._deferred_members() for member in members):
      return False
    return self._summary_is_fresh(members, inputs)

  def _summary_is_fresh(self, members, inputs):
    """Hash-based freshness of the *summaries* (vector not consulted)."""
    for member in members:
      stored = self._store.get("symbol", member)
      record = self._store.get("symbol", f"index:{member}") or {}
      if stored is None:
        return False
      if stored["coordinates"]["ast_hash"] != inputs["member_hashes"][member]:
        return False
      if record.get("summary_input_hash") != inputs["input_hash"]:
        return False
    return True

  def _item_inputs(self, item, graph):
    """Everything the LLM sees and the freshness hash covers.

    Context deps are the members' static callees plus, for class
    items, the method summaries the class prompt is built from.
    """
    members = item["members"]
    dep_ids = set(self._static_dependencies(members, graph))
    dep_ids.update(item.get("methods", ()))
    dep_context = [(dep_id, self._current_summary(dep_id)) for dep_id in sorted(dep_ids)
                  ]
    parts = []
    member_hashes = {}
    for member in members:
      symbol = graph.symbols[member]
      member_hashes[member] = symbol.ast_hash
      parts.append([member, symbol.ast_hash])
    for dep_id, _summary in dep_context:
      dep_symbol = graph.symbols.get(dep_id)
      parts.append([dep_id, dep_symbol.ast_hash if dep_symbol else "?"])
    # The module context (imports/using/globals) is part of the
    # summary's prompt input: editing any of it must invalidate.
    for member in members:
      symbol = graph.symbols[member]
      parts.append(["module_context", self._module_context_block(symbol.relative_path)])
    parts.append(["context", [text for _id, text in dep_context]])
    return {
        "member_hashes": member_hashes,
        "dep_context": dep_context,
        "input_hash": content_digest(parts),
    }

  @staticmethod
  def _static_dependencies(members, graph):
    """Static callees of the members via the memoized adjacency map.

    O(members) per call: this sits on the summarize stage's hot path
    (once per work item, in front of the freshness skip) — the old
    per-item scan of all edges was O(items x edges), measured at ~46s
    of pure-Python CPU on fmt and minutes on abseil.
    """
    adjacency = graph.adjacency()
    deps = set()
    for member in members:
      deps.update(adjacency.get(member, ()))
    return deps

  def _current_summary(self, symbol_id):
    """This run's summary when available, else the stored one."""
    fresh = self._summaries.get(symbol_id)
    if fresh is not None:
      return fresh
    stored = self._store.get("symbol", symbol_id)
    if stored is not None:
      return stored.get("summary") or ""
    return ""

  # -- prompt + LLM ---------------------------------------------------

  def _build_prompt(self, item, inputs):
    dep_lines = "\n".join(f"- {dep_id}: {summary or '(no summary yet)'}"
                          for dep_id, summary in inputs["dep_context"])
    context = f"\n\nDependency summaries:\n{dep_lines or '(none)'}"
    extra = self._web_context_for(item)
    if extra:
      context += extra
    blocks = [self._symbol_source_block(member) for member in item["members"]]
    summary_budget, returns_budget = prompts.summary_budgets(self._max_summary_chars)
    if len(item["members"]) == 1:
      member = item["members"][0]
      symbol = self._graph_symbols[member]
      return prompts.SUMMARY_PROMPT.format(
          qualified_name=symbol.qualified_name,
          signature=symbol.signature or "(none)",
          source_context="\n\n".join(blocks) + context,
          summary_budget=summary_budget,
          returns_budget=returns_budget,
      )
    return prompts.SUMMARY_CLUSTER_PROMPT.format(
        cluster_context="\n\n".join(blocks),
        dependency_summaries=(dep_lines or "(none)") + extra,
        summary_budget=summary_budget,
        returns_budget=returns_budget,
    )

  def _web_context_for(self, item):
    """KNOWN usage + persisted websearch findings as prompt context.

    Context lines appended to the dependency-summaries block:
    1. KNOWN roots with a usage surface — the model should lean on its
       prior knowledge (``uses pandas.read_csv``), never search.
    2. Unresolvable roots with persisted findings, in either key
       shape: a ``root|api`` key renders the per-API summary line
       (``- {api} ({title}): {summary}``) only for symbols attributed
       to that API by this run's usage surface (``api_symbols``), a
       bare ``root`` key renders the root-level fallback digest
       (title + excerpt). Not-found markers (empty title/summary/excerpt)
       render nothing.
    Empty when the item touches neither.
    """
    package = self._package
    members = set(item["members"])
    known_roots = sorted(
        root for root in self._usage if root not in self._websearch_lanes and
        KnownEcosystemRegistry.classify(root) is EcosystemClassification.KNOWN and
        members.intersection(self._usage[root]["symbols"]))
    # Findings-key shapes split first so the lane decoder sees the
    # root part, not the joined key. Per-API entries render only for
    # symbols this run attributed to that API (usage[root]
    # ["api_symbols"]); the not-found markers carry an empty summary
    # and render nothing.
    api_lines = []
    root_lines = []
    web_roots = []
    for key, digest in sorted(self._websearch_findings.items()):
      if "|" in key:
        root, api_name = key.split("|", 1)
        using = set(self._usage.get(root, {}).get("api_symbols", {}).get(api_name, ()))
        if not members.intersection(using):
          continue
        summary = digest.get("summary") or ""
        if not summary:
          continue  # not-found marker: nothing authoritative to show
        api_lines.append(
            f"- {api_name} ({digest.get('title') or 'no title'}): {summary}")
        continue
      root = key
      if not (self._lane_language(root) != package.language or
              members.intersection(self._usage.get(root, {}).get("symbols", ()))):
        continue
      web_roots.append(root)
      fallback = "(fetch failed; treat as unknown)"
      root_lines.append(f"- {root} ({digest.get('title') or 'no title'}): "
                        f"{digest.get('excerpt') or fallback}")
    lines = []
    if known_roots:
      api_lines_known = "\n".join(
          f"- {root}: {', '.join(self._usage[root]['apis'][:8])}"
          for root in known_roots)
      lines.append("\n\nWell-known dependencies in use (rely on prior "
                   f"knowledge of these):\n{api_lines_known}")
    if api_lines:
      lines.append("\n\nWeb research for unknown dependencies "
                   "(APIs summarized from the web):\n" + "\n".join(api_lines))
    if root_lines:
      lines.append("\n\nWeb research for unknown dependencies "
                   f"(from {', '.join(web_roots)}):\n" + "\n".join(root_lines))
    return "".join(lines)

  def _module_context_block(self, relative_path):
    header = (self._module_headers or {}).get(relative_path)
    return module_context_block(header, self._max_context_lines)

  def _symbol_source_block(self, symbol_id):
    symbol = self._graph_symbols[symbol_id]
    text = self._file_texts.get(symbol.relative_path, "")
    module_context = self._module_context_block(symbol.relative_path)
    lines = text.splitlines()
    chunk = "\n".join(lines[max(symbol.start_line - 1, 0):symbol.end_line])
    header = ""
    if symbol.parent_symbol_id:
      parent = self._graph_symbols.get(symbol.parent_symbol_id)
      if parent is not None:
        ptext = self._file_texts.get(parent.relative_path, "")
        header = "\n".join(ptext.splitlines()[max(parent.start_line -
                                                  1, 0):parent.start_line + 2]) + "\n"
    if module_context:
      module_context += "\n"
    return (f"{module_context}"
            f"### {symbol_id} ({symbol.kind})\n"
            f"signature: {symbol.signature or '(none)'}\n"
            f"{header}{chunk}")

  def _upsert_member(self, member, entry, inputs, graph):
    symbol = self._graph_symbols[member]
    metadata = self._build_member_metadata(member, entry, graph)
    try:
      embedding = self._gateway.embed(self._embedding_text(metadata, symbol))
    except GatewayError as error:
      # Summary intact, vector missing: persist structurally (keeps the
      # symbol text-searchable) and mark the item embed-deferred. The
      # freshness marker lets the repair pass go embed-only.
      self._persist_structural(member, metadata, graph)
      self._store.set(
          "symbol", f"index:{member}", {
              "summary_input_hash": inputs["input_hash"],
              "updated_at_version": self._package.version,
          })
      self._summaries[member] = metadata.summary
      raise _EmbeddingError(str(error)) from error
    self._upsert_embedded(member, metadata,
                          sorted(self._static_dependencies([member], graph)), embedding)
    self._store.set(
        "symbol", f"index:{member}", {
            "summary_input_hash": inputs["input_hash"],
            "updated_at_version": self._package.version,
        })
    self._summaries[member] = metadata.summary

  def _build_member_metadata(self, member, entry, graph):
    symbol = self._graph_symbols[member]
    summary = entry["summary"] + _returns_suffix(entry.get("returns_desc"))
    package = self._package
    coordinates = SourceCoordinate(
        package_id=package.package_id,
        version=package.version,
        relative_path=symbol.relative_path,
        start_line=symbol.start_line,
        end_line=symbol.end_line,
        ast_hash=symbol.ast_hash,
    )
    metadata = SymbolMetadata(
        symbol_id=symbol.symbol_id,
        package_id=package.package_id,
        parent_symbol_id=symbol.parent_symbol_id,
        kind=symbol.kind,
        qualified_name=symbol.qualified_name,
        signature=symbol.signature,
        summary=summary,
        parameters_desc=dict(entry.get("parameters_desc") or {}),
        coordinates=coordinates,
        decl_coordinates=symbol.decl_coordinates,
        max_summary_chars=self._max_summary_chars,
    )
    return metadata

  def _persist_structural(self, member, metadata, graph):
    """Persist the structural record before any embedding call.

    Every deferral path (chat failure, cascade skip, embed failure)
    leaves the symbol text-searchable — the regression guard for the
    real-repo run where a mid-summarize 401 erased the whole package.
    """
    self._store.upsert_symbol(
        metadata,
        dependencies=sorted(self._static_dependencies([member], graph)),
        embedding=None,
    )

  def _upsert_embedded(self, member, metadata, dependencies, embedding):
    """Upsert with the embedding, classifying width mismatches.

    N-09: a store built for a different embedding dimension rejects the
    vector row with a typed error; the same rows are rewritten without
    the vector (the aborted call's autocommit scope rolled its KV/FTS
    rows back, the explicit-transaction path is idempotent) and the
    caller's `_EmbeddingError` handler marks the item embed-deferred —
    summary intact, no crash of the summarize stage.
    """
    try:
      self._store.upsert_symbol(
          metadata,
          dependencies=dependencies,
          embedding=embedding,
      )
    except EmbeddingDimensionError as error:
      self._store.upsert_symbol(
          metadata,
          dependencies=dependencies,
          embedding=None,
      )
      raise _EmbeddingError(str(error)) from error

  @staticmethod
  def _embedding_text(metadata, symbol):
    keywords = " ".join(symbol.keywords or ())
    return " ".join(part for part in (metadata.qualified_name, metadata.signature,
                                      metadata.summary, keywords) if part)

  def _gc_stage(self, graph):
    # GC's live set must be the *persisted* id set: the graph carries the
    # post-disambiguation ids (overload secondaries gained suffixes), so
    # deriving it from raw parse results would delete fresh records.
    current = set(graph.symbols)
    removed = 0
    for record in list(self._store.scan("symbol")):
      # Only real symbol records carry package_id; bookkeeping records
      # (index:*, pkg:*:dep_tree_hash) do not and are skipped by this.
      if record.get("package_id") != self._package.package_id:
        continue
      symbol_id = record.get("symbol_id")
      if symbol_id and symbol_id not in current:
        self._store.delete_symbol(symbol_id)
        self._store.delete("symbol", f"index:{symbol_id}")
        removed += 1
    # Deferred marks for symbols that vanished from the graph are
    # stale bookkeeping; drop them so the side record stays truthful.
    for key, entry in list(self._deferred.items()):
      entry["members"] = [m for m in entry["members"] if m in current]
      if not entry["members"]:
        del self._deferred[key]
    return removed


def _returns_suffix(returns_desc):
  """The pipeline-appended returns clause; shared with the validators
  so the length cap applies to the exact stored composition."""

  return f" Returns: {returns_desc}" if returns_desc else ""


def _validate_flat_response(max_summary_chars=300):
  """Validator factory for the single-symbol summary schema.

  ``summary``/``returns_desc``/``keywords`` are required (the prompt
  asks for them); ``parameters_desc`` may be omitted when the symbol
  has no parameters. The summary cap mirrors the prompt's instruction
  and `SymbolMetadata`'s construction check: feeding it back as a
  validation problem drives the corrective-retry loop instead of
  crashing at construction. LLM ``keywords`` are accepted but not
  stored — `SymbolMetadata` carries no keywords field and parse-time
  keywords (decorators, C++ specifiers) already feed the embedding
  text.
  """

  def validate(raw):
    if not isinstance(raw, dict):
      return "the response must be a JSON object"
    allowed = {"summary", "parameters_desc", "returns_desc", "keywords"}
    unknown = set(raw) - allowed
    if unknown:
      return f"unknown fields: {sorted(unknown)}"
    for field in ("summary", "returns_desc", "keywords"):
      if field not in raw:
        return f"missing field: {field}"
    if not isinstance(raw["summary"], str) or not raw["summary"].strip():
      return "summary must be a non-empty string"
    if not isinstance(raw["returns_desc"], str):
      return "returns_desc must be a string"
    # The pipeline composes the stored blurb as
    # "<summary> Returns: <returns_desc>"; the cap applies to the
    # composed string, exactly what SymbolMetadata enforces.
    composed = raw["summary"] + _returns_suffix(raw.get("returns_desc") or "")
    if len(composed) > max_summary_chars:
      return (f"summary must be <= {max_summary_chars} characters"
              f" (composed blurb would be {len(composed)})")
    if (not isinstance(raw["keywords"], list) or
        not all(isinstance(k, str) for k in raw["keywords"])):
      return "keywords must be a list of strings"
    params = raw.get("parameters_desc")
    if params is not None and not isinstance(params, dict):
      return "parameters_desc must be an object"
    return None

  return validate


def _validate_cluster_response(members, max_summary_chars=300):
  """Validator bound to a cluster's member ids (corrective retry loop)."""

  def validate(raw):
    if not isinstance(raw, dict) or set(raw) != {"symbols"}:
      return ('the response must be a JSON object with exactly the key '
              '"symbols"')
    entries = raw["symbols"]
    if not isinstance(entries, list):
      return '"symbols" must be a list'
    seen = set()
    for entry in entries:
      if not isinstance(entry, dict):
        return "every entry must be a JSON object"
      symbol_id = entry.get("symbol_id")
      if symbol_id not in members:
        return f"unknown symbol_id {symbol_id!r}; expected {sorted(members)}"
      if symbol_id in seen:
        return f"duplicate entry for {symbol_id!r}"
      seen.add(symbol_id)
      for field in ("summary", "returns_desc"):
        if not isinstance(entry.get(field), str):
          return f"{field} must be a string for {symbol_id!r}"
      composed = entry["summary"] + _returns_suffix(entry.get("returns_desc") or "")
      if len(composed) > max_summary_chars:
        return (f"summary must be <= {max_summary_chars} characters for"
                f" {symbol_id!r} (composed blurb would be {len(composed)})")
      params = entry.get("parameters_desc")
      if params is not None and not isinstance(params, dict):
        return f"parameters_desc must be an object for {symbol_id!r}"
    missing = set(members) - seen
    if missing:
      return f"missing summaries for {sorted(missing)}"
    return None

  return validate
