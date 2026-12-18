"""Language-agnostic AST extraction.

A `LanguageAdapter` turns one source file into raw `ExtractedSymbol`
records plus module-level imports. The interesting, heavily documented
part is `normalized_serialization()`: the **normalized AST hash** used for
change detection throughout the pipeline. Its contract is deliberately
narrow (see its docstring): formatting-only edits must not change the
hash, token-level edits must.

Data flow: source file (bytes) -> adapter.parse() -> ParseResult
  {symbols: [ExtractedSymbol], module_imports: ModuleImports,
   module_header: ModuleHeader, backend: str}

`ExtractedSymbol` fields: symbol_id, qualified_name, kind, signature,
parameters_desc, returns_desc, relative_path, start_line, end_line,
ast_hash, summary (empty at parse time — filled later by the pipeline's
summarize stage).

`ModuleImports` groups raw import strings by language-specific groups
(e.g. C++: cpp_system, cpp_local; Python: python). The ImportGate
classifies each root as INTERNAL / KNOWN / EXTERNAL using these groups.

`ModuleHeader` carries top-of-file comments/docstrings that become the
`Module context:` prompt block for LLM summarization — capped at
`max_context_lines` config value.

Why normalized AST hash instead of `node.__repr__`: grammar versions
differ between libclang releases, so `__repr__` is unstable. The
normalized hash strips whitespace/comments and canonicalizes token
sequences so formatting-only edits produce the same hash while
token-level edits change it — this drives the re-parse pass's change
detection (skip unchanged files, only re-parse what changed).

Design notes:

* *Why walk the tree instead of ``node.__repr__``?* Grammar versions bump
  node type names across releases (e.g. ``terminator`` vs ``;``). Hashing
  a canonical walk of ``type`` + identifier literals is stable across
  grammar patch releases; ``__repr__`` embeds volatile pointer/state
  information.
* *Why not use line/column positions in the hash?* They shift when
  unrelated lines are added above a symbol — a pure-move or a comment
  insertion would invalidate summaries for no semantic reason.
* *Why must normalization skip comments?* The indexer requires that a
  receiver call (``obj.method()``) without static resolution stays
  *evidence* — creating an edge for it would couple unrelated methods and
  poison SCC collapse (a false cycle makes two summarize-as-one units).

* *Why do adapters carry the language's import grammar?* Downstream
  stages never parse import strings themselves: the import gate only
  sees the tokens an adapter chose to report, so every stage that
  branches on language shape (gate ladders, websearch lane keys and
  query templates, verdict-key prefixes) delegates to the adapter
  instead of growing its own per-language conditionals.
"""

import hashlib
import os

from ai_librarian.models import LANGUAGE_TAGS

__all__ = [
    "LanguageAdapter",
    "ParseError",
    "ParseResult",
    "adapter_for_language",
    "get_adapter",
    "languages",
    "register_language",
]


class ParseError(Exception):
  """Raised when a language grammar cannot parse or a walker is confused."""


def _require_package_root(package_root):
  """Validate the adapter-defining ``package_root`` argument.

  Every adapter instance is bound to one package root directory:
  root detection reads that tree and naming is phrased against the
  detected roots, so a missing, empty, nonexistent, or non-directory
  root is a programming error — hard-fail here rather than minting
  rootless names no import can spell. Returns the absolute path.

  Raises:
    ValueError: The root is missing/empty, not a string-like path,
      does not exist, or is not a directory.
  """
  if package_root is None or (isinstance(package_root, str) and
                              not package_root.strip()):
    raise ValueError("LanguageAdapter requires a non-empty package_root directory")
  try:
    candidate = os.fspath(package_root)
  except TypeError as error:
    raise ValueError(
        f"LanguageAdapter package_root must be a path, got {package_root!r}") from error
  if not isinstance(candidate, str) or not candidate.strip():
    raise ValueError("LanguageAdapter requires a non-empty package_root directory")
  absolute = os.path.abspath(candidate)
  if not os.path.exists(absolute):
    raise ValueError(f"LanguageAdapter package_root does not exist: {absolute!r}")
  if not os.path.isdir(absolute):
    raise ValueError(f"LanguageAdapter package_root is not a directory: {absolute!r}")
  return absolute


class ParseContext:
  """Everything a semantic adapter needs from the outside, in one object.

  The parse stage builds one per package and injects it into the
  adapters (see ``LanguageAdapter.__init__``). It is deliberately a
  plain bag of values + one callable — adapters never reach back into
  the stage, and the stage never asks *how* a language parses; the
  boundary is: "here are the files, the texts, the wiring — give me
  results."

  Attributes:
    texts: ``{rel: str}`` — pre-read source texts for the files being
      parsed (walk order); adapters consume instead of re-reading,
      and must fall back to disk for files missing here.
    run_parse: ``(ParseRequest) -> Reply`` — the worker dispatch
      (shared pool or one-shot executor). Semantic adapters build
      their spawned-child requests and send them here; ``None`` means
      no worker is wired (rootless/test construction), which a
      semantic adapter must treat as "backend unavailable".
    flag_groups_for: ``(package_root) -> flag_groups | None`` —
      resolved compile-db/heuristic flags for the C++ pass.
    flags_schema_for: ``(flag_groups) -> str`` — cache-schema tag for
      the flags (cdb-v1 vs heuristic).
    session_cache_dir: AST persistence dir for the clang child.
    env_include_dirs: extra include dirs from the environment.
    manifests: package manifest records, for adapter scope/ordering
      hooks.
  """

  def __init__(self,
               texts=None,
               run_parse=None,
               flag_groups_for=None,
               flags_schema_for=None,
               session_cache_dir=None,
               env_include_dirs=(),
               manifests=()):
    self.texts = dict(texts or {})
    self.run_parse = run_parse
    self.flag_groups_for = flag_groups_for
    self.flags_schema_for = flags_schema_for
    self.session_cache_dir = session_cache_dir
    self.env_include_dirs = tuple(env_include_dirs or ())
    self.manifests = tuple(manifests or ())
    #: Run-scope accumulators the adapters stamp as their passes
    #: complete (the pipeline's run stats read these; the stage never
    #: parses outcomes itself). ``resolve_events`` is the union across
    #: passes; ``files_covered`` counts attributed files.
    self.resolve_events = []
    self.tus_parsed = 0
    self.files_covered = 0

  def record_outcome(self, outcome):
    """Fold one worker outcome into the run-scope accumulators."""
    self.resolve_events.extend(outcome.resolve_events or ())
    self.tus_parsed += outcome.tus_parsed or 0
    self.files_covered += outcome.files_covered or 0


class LanguageAdapter:
  """Base class for per-language symbol extractors.

  Subclasses implement `parse` — a *batch* entry point: the caller hands
  over the whole set of package files belonging to the language, and the
  adapter alone decides how they are parsed (in-process structural walk,
  whole-package semantic pass in a spawned child, or synthetic
  single-file passes for stragglers). Nothing above `parsing/` reasons
  about *how* a language parses; that is the point of the contract.
  Subclasses must also set `LANGUAGE_NAME` and `EXTENSIONS` (used by
  `get_adapter` dispatch). Instances carry per-package context — the
  package's derived import roots and one optional ``ParseContext`` (the
  worker-runner wiring, injected by the pipeline; ``None`` for
  rootless/test use). An instance is
  bound to exactly one package: the pipeline builds one instance per
  language per package and reuses it for that package's parse and for
  the downstream naming hooks (call graph, import gate). Instances
  hold no per-file state and are cheap to duplicate, so parallel
  workers may each construct their own copy with the same roots.
  Callers construct adapters with the session explicitly — no module
  lookups.

  Attributes:
    LANGUAGE_NAME: Lowercase language tag, e.g. ``python``, ``cpp``.
    EXTENSIONS: File suffixes (with leading dot) routed to this adapter,
      e.g. ``(".py",)`` or ``(".cpp", ".cc", ".hpp", ".h")``.
    IMPORT_GROUPS: Ordered names of the import groups the adapter emits
      into `ModuleImports.imports`, most-local first (Python emits
      ``("python",)``, C++ emits ``("cpp_local", "cpp_system")``).
      Downstream stages (the import gate, the websearch lane) iterate
      this declaration instead of hard-coding per-language field
      names, so adding a language never touches those stages.
    WORKER_KIND: Which isolation worker this language needs, or
      ``None`` for in-process parsing. Pure infrastructure: the parse
      stage uses it to pick the spawned-child route (``"clang"`` /
      ``"slang"``) and to phrase capability errors; it never implies
      a parse *strategy* — how files are grouped into passes stays
      inside the adapter's `parse`.
    DECLARED_FILE_ATTRIBUTION: Whether call edges may carry
      ``declared_file`` evidence that the import gate resolves
      through the reverse-include index. A backend property, not a
      grammar property: tree-sitter alone cannot prove where a
      declaration lives, only the semantic backend can.

  Subclasses may also override the import-grammar hooks below. Every
  hook is a pure function of its arguments so callers may cache per
  raw-import string.
  """

  LANGUAGE_NAME = ""

  #: Root tokens the language's own installation always provides:
  #: stdlib module names for Python, compiler-internal include dirs for
  #: C++. Consumed verbatim by the import gate's KNOWN verdict.
  BUILTIN_ROOTS = frozenset()
  EXTENSIONS = ()
  IMPORT_GROUPS = ()
  WORKER_KIND = None
  DECLARED_FILE_ATTRIBUTION = False

  def __init__(self, package_root, parse_ctx=None):
    #: Optional :class:`ParseContext` — the parse stage's runner wiring
    #: (worker dispatch, flag groups, session cache dir, manifests).
    #: Semantic adapters drive their spawned-child passes through it;
    #: in-process adapters and rootless/test construction ignore it.
    #: Injected by the pipeline so no adapter ever links libclang or
    #: pyslang itself (the parsing isolation rule).
    self.parse_ctx = parse_ctx
    #: Absolute path of the owning package's root directory. Every
    #: adapter instance is *path-bound*: root detection reads the
    #: tree and manifests under this directory, and the naming hooks
    #: (``module_prefix``, ``local_module_names``) are phrased
    #: against the detected roots. There is deliberately no rootless
    #: convention — an instance without a real package root would
    #: mint names (``src.pkg.mod``) that no import can ever spell.
    self.package_root = _require_package_root(package_root)
    #: `(roots, origin)` as detected by :meth:`detect_import_roots`
    #: from the bound tree in ``__init__``. ``roots`` are the
    #: package's importable top-level names; ``origin`` is the
    #: provenance vocabulary of `PackageRecord.FACT_ORIGINS`
    #: (``"manifest"`` / ``"observed"`` / ``"derived"`` /
    #: ``"unknown"``). Languages without a root concept keep
    #: ``((), "unknown")``. The parse stage publishes this finding
    #: onto the package record, so detection (adapter) and naming
    #: (adapter) share one source of truth.
    self.detected_roots = self.detect_import_roots(self.package_root)
    #: The owning package's importable roots (see ``detected_roots``).
    #: Naming hooks are phrased against these roots: a ``src/``-layout
    #: package named ``pkg`` mints ``pkg.…`` from ``src/pkg/…``
    #: paths. Named ``package_roots``, not ``import_roots``: the
    #: latter is the :meth:`import_roots` grammar hook (roots of ONE
    #: raw import), and an instance attribute would shadow it.
    self.package_roots = self.detected_roots[0]

  @staticmethod
  def detect_import_roots(package_root):
    """Detect a package's importable roots from its on-disk tree.

    Runs once, in ``__init__``, against the bound ``package_root``:
    the adapter that owns the language's import semantics reads its
    own manifests and source tree (self-import evidence, layout
    conventions) and reports the roots its naming hooks will mint
    against. Detection is the adapter's job — never the generic
    loader's, which does not interpret any language's roots.

    Args:
      package_root: Absolute existing directory (validated by
        ``__init__`` before this hook runs).

    Returns:
      tuple[tuple[str, ...], str]: ``(roots, origin)`` where
      ``origin`` is one of ``"manifest"``, ``"observed"``,
      ``"derived"``, ``"unknown"`` — the provenance recorded on the
      package. Languages without an import-root concept inherit
      the empty ``"unknown"`` result.
    """
    del package_root
    return (), "unknown"

  def parse(self, files):
    """Parse one language's whole file set for the package.

    The only extraction entry point above `parsing/`. The caller
    hands over every in-scope file of this language; the adapter
    alone decides how they are parsed — the strategy (in-process
    structural walk, one whole-package semantic pass in a spawned
    child, or synthetic single-file passes for stragglers) is an
    implementation detail invisible to the caller. Files whose text
    the caller has already read are handed over in
    ``self.parse_ctx.texts`` when present.

    Args:
      files: Package-root-relative paths, in walk order. Each path is
        used for `ExtractedSymbol` ``relative_path``.

    Returns:
      dict[str, ParseResult | None]: one entry per input path.
      ``None`` marks a file the adapter could not parse (the caller
      records a parse exception; the run continues).

    Raises:
      ParseError: If the grammar or backend is fundamentally unusable
      (missing toolchain, worker crash). Per-file soft failures must
      be returned as ``None`` entries, never raised.
    """
    raise NotImplementedError

  def module_prefix(self, file_path):
    """Dotted module prefix for one file's qualified names, or ``""``.

    Python names symbols ``mod.fn``/``mod.Class.method``; C++ names
    them ``ns::Class::method`` (no file-derived prefix). The call
    graph's scope-candidate enumeration (module-scope candidates) and
    the adapters' symbol naming share this one convention, so a
    language whose qualified names carry no module component returns
    the empty string and the graph falls back to namespace scope.

    Instance method (not static): prefix minting is phrased against
    the owning package's ``import_roots`` — ``src/pkg/mod.py`` in a
    package rooted at ``pkg`` prefixes ``pkg.mod``, never
    ``src.pkg.mod``. Callers that hold no instance (unit contexts)
    construct ``AdapterClass()`` for the rootless convention.
    """
    del file_path
    return ""

  @staticmethod
  def is_builtin_import(raw_import, roots, system_dirs=None):
    """Whether one raw import names the language's own toolchain.

    Only consulted after every root candidate failed the local/index/
    registry ladder, so the default — no builtin claim — sends the
    import to the external verdict, where research lanes live.
    Args mirror :meth:`import_roots` so implementations can key on
    the raw written form (C++ bracket vs quoted) as well as roots.

    ``system_dirs`` threads the toolchain's real include search path
    (``ClangBackend.system_include_dirs()``) through the shared gate:
    languages that classify by path *existence* use it; languages
    with an authoritative in-process list (Python's
    ``sys.stdlib_module_names``) ignore it. ``None`` means no probed
    toolchain — implementations degrade to their documented fallback.
    """
    del raw_import, roots, system_dirs
    return False

  @staticmethod
  def import_roots(raw_import):
    """Root tokens an import string is matched against.

    Args:
      raw_import: Import string exactly as the adapter recorded it.

    Returns:
      tuple[str, ...]: Match candidates, most specific first; empty
      when the string names the language's own runtime (C++ bracket
      include without a directory, ``<vector>``) and is therefore
      KNOWN without consulting any package index.
    """
    return (raw_import.split(".")[0],)

  @staticmethod
  def normalize_root(root):
    """Canonical form of a root token for index/local matching.

    Deliberately language-agnostic: the implementation lowercases —
    that keeps Python (case-insensitive by project convention) correct
    *and* preserves today's behavior for every language until a
    language-specific matcher is warranted. (Noted wart: lowercasing
    collides case-distinguished C++ names; fixing that is a behavior
    change and out of scope for this refactor.)
    """
    return root.lower().replace("-", "_")

  def local_module_names(self, rel_path, package_root):
    """Importable names one *inside* file contributes to a package.

    Instance method (not static): the names a file creates are
    phrased against the owning package's ``import_roots``, so
    ``src/pkg/mod.py`` contributes ``pkg``/``pkg.mod``, never
    ``src.…``. Callers that hold no instance (unit contexts)
    construct ``AdapterClass()`` for the rootless convention.

    Args:
      rel_path: File path relative to the workspace root, POSIX
        separators.
      package_root: Package manifest name (never a path).

    Returns:
      Iterable[str]: Names importable from sibling files — path
      anchors (never module files themselves) in the language's
      own anchor syntax; the adapter documentation describes the
      concrete shape.
    """
    del package_root
    return (rel_path,)

  def include_candidates(self, raw_import, including_rel, include_dirs=()):
    """Ordered file-relative candidates for one spelling (the ladder).

    The gate tries each candidate, in order, against its parse
    results; the first contained candidate that exists wins. This is
    an *instance* hook — adapters phrase candidates against the
    package they are bound to (detected include dirs, declared
    filelists), which class-level state cannot see. The default
    delegates to :meth:`resolve_file_relative` so existing adapters
    (and the legacy class-callable shim) keep working unchanged.

    Args:
      raw_import: Import string exactly as the adapter recorded it.
      including_rel: Workspace-relative path of the including file.
      include_dirs: Workspace-relative include directories the
        project's build evidence contributes for the including file,
        in search order. Adapters that cannot use them ignore them.

    Returns:
      tuple[str, ...]: Contained workspace-relative POSIX candidates
        in try-order; empty when the spelling has no file-relative
        grammar.
    """
    resolved = type(self).resolve_file_relative(raw_import, including_rel)
    return (resolved,) if resolved else ()

  @staticmethod
  def resolve_file_relative(raw_import, including_rel):
    """File-relative resolution for one import, or ``None``.

    Some languages spell intra-package wiring relative to the
    *including file's* directory (C++ quoted includes resolve
    against it first, per the C preprocessor's quote form). When the
    gate's workspace-root anchor ladder finds nothing, it consults
    this hook so ``"peer.h"`` spelled from ``sub/x.h`` resolves to
    ``sub/peer.h`` instead of misclassifying as EXTERNAL.

    Args:
      raw_import: Import string exactly as the adapter recorded it.
      including_rel: Workspace-relative path of the file containing
        the import, POSIX separators.

    Returns:
      str | None: Resolved workspace-relative path (POSIX
      separators), or ``None`` when the language has no
      file-relative grammar (the default) or the raw import is not
      spelled file-relative.
    """
    del raw_import, including_rel
    return None

  @staticmethod
  def lane_key(raw_import):
    """Verdict-key and websearch-lane identifier for one raw import.

    Returns the lane key for a single unresolvable import. Python
    keeps the bare root (``requests``) so its verdict keys and lane
    keys stay dotted names.
    """
    return raw_import.split(".")[0]

  @staticmethod
  def owns_lane_key(root):
    """Whether this adapter's ``lane_key`` convention produced ``root``.

    The inverse of :meth:`lane_key`: the lanes module asks every
    registered adapter instead of hardcoding prefix spellings, so a
    language with a distinct lane-key prefix registers its claim
    here and the decoder needs no change. The default (bare dotted
    root) claims nothing — unprefixed keys are the fallback.

    Args:
      root: A lane key (or verdict key) whose language is in question.
    """
    del root
    return False

  @staticmethod
  def search_query(root, apis):
    """Websearch query for one unresolvable external dependency.

    Args:
      root: Lane key (from :meth:`lane_key`).
      apis: First few API names the dependent package touches.
    """
    return f"{root} python library {' '.join(apis[:3])}".strip()

  def declared_source_files(self, manifests):
    """Manifest-declared source surface for scope enforcement.

    Returns the workspace-relative paths of this language's files the
    package's own declarations name, or ``None`` when the package
    declares nothing usable (the caller then falls back to tree
    discovery for this language). An empty tuple is a declaration of
    an empty surface — distinct from ``None``. Readings are textual
    and non-executing by contract: manifests are parsed, never run.

    Args:
      manifests: The package's ``ManifestInfo`` records; only the
        kinds this adapter owns are consulted.
    """
    del manifests
    return None

  @staticmethod
  def search_api_query(root, api_name):
    """Targeted websearch query for one used API of a root.

    Per-API lane query shape (per-API websearch change, git f3840de):
    ``"{root} python {api} reference documentation"`` — one API per
    search so the top hit documents that API, not the library at large.
    """
    return f"{root} python {api_name} reference documentation"

  @staticmethod
  def session_import_groups(raw_imports):
    """Group session-pass raw import spellings into `ModuleImports`.

    The session pass reports bare spellings with the written form
    kept (C++ keeps ``<...>`` for system includes and ``"..."`` for
    local ones); only the adapter that owns the session grammar
    knows the group split, so the parse stage delegates here
    instead of hard-coding it. The groups produced must carry the
    same raw strings the structural scan emits, so the gate sees
    identical spellings from either path.

    Args:
      raw_imports: Raw spellings exactly as the session recorded
        them for one file.

    Returns:
      dict[str, list]: Import group name -> spellings, keyed by the
      adapter's `IMPORT_GROUPS` names. The default emits no groups;
      an adapter with a spawned-child pass (non-``None`` WORKER_KIND)
      must override this (enforced at registration).
    """
    del raw_imports
    return {}

  @staticmethod
  def interpretation(record, package):
    """How an agent should import/include this symbol.

    Args:
      record: The symbol payload dict from the index.
      package: The owning package payload dict.

    Returns:
      dict | None: ``{"kind", "snippet", "symbol_ref", "origin"}``
      fragment for the fetch payload, or ``None`` when nothing
      honest can be derived (the fetcher emits its unknown form).
    """
    del record, package
    return None

  @staticmethod
  def normalized_serialization(node, source):
    """Serialize a subtree for hashing: drop comments, collapse whitespace.

    The hash input is a canonical pre-order walk emitting one token per
    line: the node ``type``, then, only for *identifier-bearing* node
    types (named leaf nodes whose text is an identifier or literal), the
    source text itself. Everything else (whitespace, comments, layout)
    is dropped. See the module docstring for why the walk beats
    ``__repr__`` and positional hashing.

    Args:
      node: tree-sitter Node (the definition subtree).
      source: The full source bytes the node indexes into.

    Returns:
      str: Multi-line canonical serialization.
    """
    lines = []
    stack = [node]
    while stack:
      current = stack.pop()
      # Comments carry zero semantic identity: formatting and
      # documentation churn must not invalidate summaries — excluded at
      # *both* stages below, because in these grammars comment nodes are
      # named leaves: their type line would otherwise leak through the
      # first stage and their text through the second.
      if current.type == "comment":
        continue
      # Stage 1: node-type line. Anonymous nodes (punctuation) are
      # skipped: they carry no semantic identity and their names can
      # change between grammar releases.
      if current.is_named:
        lines.append(current.type)
      # Stage 2: leaf text. Named *leaves* hold the actual identifiers /
      # literals (names, strings, numbers) — the only text worth
      # preserving (layout whitespace is dropped by the .strip()).
      if current.named_child_count == 0:
        text = _node_text(current, source).strip()
        if text:
          lines.append(text)
      # Reverse-push keeps the pre-order walk left-to-right so the
      # serialization is order-stable.
      stack.extend(reversed(current.named_children))
    return "\n".join(lines)

  @classmethod
  def normalized_hash(cls, node, source):
    """`normalized_serialization` -> SHA-256 hex digest."""
    return hashlib.sha256(cls.normalized_serialization(
        node, source).encode("utf-8")).hexdigest()


def _node_text(node, source):
  """Slice ``node``'s text out of ``source`` (bytes) without copying."""
  return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


class ModuleHeader:
  """Module-scope context lines for summarization prompts.

  Collected by the adapters from each source file: verbatim
  import/include lines, alias bindings, using-directives, and
  module-scope constant bindings (``(name, value_preview)`` pairs).
  Feed into SUMMARY prompts as provenance context; also part of the
  summary freshness hash-inputs.
  """

  __slots__ = ("import_lines", "bindings", "using_directives", "constants")

  def __init__(self,
               import_lines=(),
               bindings=None,
               using_directives=(),
               constants=None):
    self.import_lines = list(import_lines)
    # Bindings are "alias=target" strings, same shape as
    # ModuleImports.bindings; a dict would lose duplicates.
    self.bindings = list(bindings or [])
    self.using_directives = list(using_directives)
    self.constants = list(constants or [])


class ParseResult:
  """What one adapter call produces: symbols + this file's imports.

  ``backend`` is informational only (e.g. ``"tree_sitter"``,
  ``"libclang"``): upper layers may surface it in logs/stats but must
  never branch on it — adapters own the routing policy.
  """

  __slots__ = ("symbols", "module_imports", "module_header", "backend")

  def __init__(self,
               symbols,
               module_imports,
               module_header=None,
               backend="tree_sitter"):
    self.symbols = symbols
    self.module_imports = module_imports
    self.module_header = module_header or ModuleHeader()
    self.backend = backend


class AdapterRegistry:
  """Process-wide plugin table for language adapters.

  This is a **singleton** (the sanctioned kind of module-level state,
  alongside constants and locks): the ``@register_adapter`` decorator
  must bind adapter classes at *import* time, and consumers as diverse
  as the pipeline, the symbol graph, the source loader and the data
  models read the table lazily — none of them can receive an injected
  instance. What the singleton guarantees is that the tables are
  *private*: every access goes through the methods below, and after
  the adapter modules finish importing, nothing mutates the registry —
  it is a static plugin table, never per-run context.

  Two views over one registration:

  * by *file extension* — extraction dispatch must pick exactly one
    adapter per file;
  * by *language name* — the import gate and websearch lanes only know
    a language tag from a parse result or manifest. Extensions sharing
    one adapter collapse to one entry here.
  """

  def __init__(self):
    self._by_extension = {}
    self._by_language = {}
    self._language_order = []

  def register_adapter(self, adapter_cls):
    """Bind an adapter class to its file extensions + language tag."""
    if not adapter_cls.LANGUAGE_NAME:
      raise ValueError(f"{adapter_cls.__name__} must set LANGUAGE_NAME")
    if not adapter_cls.EXTENSIONS:
      raise ValueError(f"{adapter_cls.__name__} must set EXTENSIONS")
    # Probe the grouping hook with one spelling per bracket form: an
    # adapter with a spawned-child pass (WORKER_KIND set) that forgets
    # to override it would silently emit no imports at all, which must
    # fail here — at registration — rather than as empty gate results
    # at run time.
    if adapter_cls.WORKER_KIND and (adapter_cls.session_import_groups(["<x>", '"y"'])
                                    == {}):
      raise ValueError(f"{adapter_cls.__name__} declares WORKER_KIND="
                       f"{adapter_cls.WORKER_KIND!r} but "
                       "session_import_groups returns no groups")
    if not adapter_cls.IMPORT_GROUPS:
      raise ValueError(f"{adapter_cls.__name__} must declare at least one "
                       "IMPORT_GROUPS entry (the names it emits into "
                       "ModuleImports.imports)")
    for extension in adapter_cls.EXTENSIONS:
      if extension in self._by_extension:
        raise ValueError(f"Extension {extension} already bound")
      self._by_extension[extension] = adapter_cls
    return self.register_language(adapter_cls)

  def register_language(self, adapter_cls):
    """Add ``adapter_cls`` to the language-keyed view.

    Invoked automatically by :meth:`register_adapter`; explicit use is
    only needed for adapter classes with no extension binding.
    """
    name = adapter_cls.LANGUAGE_NAME
    if name not in LANGUAGE_TAGS:
      raise ValueError(f"{adapter_cls.__name__}.LANGUAGE_NAME must be one "
                       f"of {LANGUAGE_TAGS!r}; got {name!r}")
    if name not in self._by_language:
      self._by_language[name] = adapter_cls
      self._language_order.append(name)
    return adapter_cls

  def for_file(self, file_path):
    """The adapter class bound to ``file_path``'s extension, or None.

    None means "extension unknown" (Phase 3 logs-and-skips these).
    """
    for extension, adapter_cls in self._by_extension.items():
      if file_path.endswith(extension):
        return adapter_cls
    return None

  def for_language(self, language_name):
    """The adapter class bound to a language *name*, or None.

    :meth:`for_file` answers "which adapter for this *file*"; this hook
    answers "which adapter owns this *language tag*" — the question the
    gate and websearch lanes actually ask.
    """
    return self._by_language.get(language_name)

  def language_names(self):
    """Registered language names, in registration order."""
    return tuple(self._language_order)


#: The singleton instance (see the class docstring for why a module
#: home is required and why it is sanctioned state).
REGISTRY = AdapterRegistry()


def register_adapter(adapter_cls):
  """Class decorator: bind an adapter class to its file extensions."""
  return REGISTRY.register_adapter(adapter_cls)


def register_language(adapter_cls):
  """Add ``adapter_cls`` to the language-keyed registry view."""
  return REGISTRY.register_language(adapter_cls)


def adapter_for_language(language_name):
  """Return the adapter class bound to a language *name* (or None)."""
  return REGISTRY.for_language(language_name)


def languages():
  """Registered language names, in registration order."""
  return REGISTRY.language_names()


def get_adapter(file_path):
  """Return the adapter class bound to ``file_path``'s extension (or None)."""
  return REGISTRY.for_file(file_path)
