"""Language-agnostic AST extraction.

A `LanguageAdapter` turns one source file into raw `ExtractedSymbol`
records plus module-level imports. The interesting, heavily documented
part is `normalized_serialization()`: the **normalized AST hash** used for
change detection throughout the pipeline. Its contract is deliberately
narrow (see its docstring): formatting-only edits must not change the
hash, token-level edits must.

Design choices recorded here for future archaeology:

* *Why walk the tree instead of ``node.__repr__``?* Grammar versions bump
  node type names across releases (e.g. ``terminator`` vs ``;``). Hashing
  a canonical walk of ``type`` + identifier literals is stable across
  grammar patch releases; ``__repr__`` embeds volatile pointer/state
  information.
* *Why not use line/column positions in the hash?* They shift when
  unrelated lines are added above a symbol — a pure-move or a comment
  insertion would invalidate summaries for no semantic reason.
* *Why are call edges separate from graph edges?* The indexer requires that a
  receiver call (``obj.method()``) without static resolution stays
  *evidence* — creating an edge for it would couple unrelated methods and
  poison SCC collapse (a false cycle makes two summarize-as-one units).
"""

import hashlib

__all__ = [
    "LanguageAdapter",
    "ParseError",
    "ParseResult",
    "get_adapter",
]


class ParseError(Exception):
  """Raised when a language grammar cannot parse or a walker is confused."""


class LanguageAdapter:
  """Base class for per-language symbol extractors.

  Subclasses implement `extract_file`; they must also set `LANGUAGE_NAME`
  and `EXTENSIONS` (used by `get_adapter` dispatch). Instances are cheap
  and stateless per call, so a shared instance may be reused.

  Attributes:
    LANGUAGE_NAME: Lowercase language tag, e.g. ``python``, ``cpp``.
    EXTENSIONS: File suffixes (with leading dot) routed to this adapter,
      e.g. ``(".py",)`` or ``(".cpp", ".cc", ".hpp", ".h")``.
  """

  LANGUAGE_NAME = ""
  EXTENSIONS = ()

  def extract_file(self, file_path, content, package_root=None):
    """Extract symbols + module imports from one file.

    Args:
      file_path: Package-root-relative path, used for `ExtractedSymbol`
        ``relative_path``. The adapter never touches the filesystem;
        Phase 3 feeds bytes via ``content``.
      package_root: Absolute workspace root, for adapters whose
        backends must resolve on-disk includes (the semantic C++
        backend; purely structural adapters ignore it).
      content: Source text (str; adapters encode to bytes for tree-sitter).

    Returns:
      ParseResult: ``symbols`` (list of ExtractedSymbol) and
      ``module_imports`` (a `ModuleImports` for exactly this file).

    Raises:
      ParseError: If the grammar cannot parse or a walker is confused.
    """
    raise NotImplementedError

  def resolve_backend(self, file_path, content):
    """Report which extraction backend this file will route to.

    Adapters may internally host several extraction backends (e.g. a
    fast structural parser plus a semantic fallback). The choice is a
    pure function of ``(file_path, content)`` so runs stay
    deterministic and file stamps remain meaningful. The default routes
    everything to the structural parser.

    Args:
      file_path: Package-root-relative path.
      content: Source text (str).

    Returns:
      str: Backend tag; purely informational for logging/stats. Upper
      layers call `extract_file` either way and must not branch on this.
    """
    return "tree_sitter"

  # -- helpers shared by all adapters -----------------------------------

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


_ADAPTERS = {}


def register_adapter(adapter_cls):
  """Class decorator: bind an adapter class to its file extensions."""
  if not adapter_cls.LANGUAGE_NAME:
    raise ValueError(f"{adapter_cls.__name__} must set LANGUAGE_NAME")
  if not adapter_cls.EXTENSIONS:
    raise ValueError(f"{adapter_cls.__name__} must set EXTENSIONS")
  for extension in adapter_cls.EXTENSIONS:
    if extension in _ADAPTERS:
      raise ValueError(f"Extension {extension} already bound")
    _ADAPTERS[extension] = adapter_cls
  return adapter_cls


def get_adapter(file_path):
  """Return the adapter class bound to ``file_path``'s extension.

  Args:
    file_path: Any path; only the suffix matters.

  Returns:
    type[LanguageAdapter] | None: The registered adapter class, or None
    if the extension is unknown (Phase 3 logs-and-skips these).
  """
  for extension, adapter_cls in _ADAPTERS.items():
    if file_path.endswith(extension):
      return adapter_cls
  return None
