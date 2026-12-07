"""Language adapter for C++ sources.

Extracts free functions, classes/structs, namespaces (qualified with
``::``), and primary templates, plus member functions declared in-class
and *defined out of line* (``Shape::helper()``). Because a C++ symbol
often spans two files — declaration in a header, definition in an
``.cpp`` — extraction is per-file here and **merge happens at the
package level** (see ``merge_header_and_impl``): `extract_file` marks
body-less member declarations so the merge step can pair them with
their out-of-line definitions.

Data flow per C++ file:

  source text -> libclang translation unit -> AST walk ->
    ExtractedSymbol per definition (name, qualified_name with :: scope,
    kind, signature, line spans, ast_hash) +
    ModuleImports{cpp_system: [<...>], cpp_local: ["..."]} +
    ModuleHeader (top-of-file comments)

Import bracket spellings are preserved (<...> for system, "..." for
local) so the ImportGate can distinguish them later:
  - cpp_system: #include <vector> -> KNOWN (language header)
  - cpp_local: #include "foo.h" -> INTERNAL (same package) or EXTERNAL

Symbol span coverage: the session walk attributes each cursor by
``cursor.location.file``, so headers pulled in by multiple TUs are
attributed to their defining file — not over-attributed to the rescue
target like the old per-file wrapper parse did.

Why per-file extraction with package-level merge: a C++ symbol's
declaration and definition often live in different files. The adapter
extracts what's visible in one TU; `merge_header_and_impl` (called at
the pipeline level) pairs body-less declarations with their
to produce complete symbol records.

Design notes:

* *Why merge at package level, not inside `extract_file`?* A single
  ``extract_file`` call sees one file; pairing a header with its impl
  requires the whole file set. Keeping `extract_file` pure per-file
  ("the adapter never touches the filesystem") and making the
  merge a pure function of ``list[ParseResult]`` keeps both testable.
* *Why `#include <x>` vs `#include "x"` split?* Angle-bracket includes
  are the ecosystem signal (stdlib/boost/Eigen — KnownEcosystemRegistry
  input); quoted includes are intra-package wiring. They must not be
  conflated, or the Phase 3 INTERNAL/EXTERNAL gate gets noise.
* *Why record both decl and def spans?* ``coordinates`` point at
  the definition (fetch_symbol_source shows the body);
  ``decl_coordinates`` point at the header declaration (where an agent
  would read the interface). For in-class definitions the spans coincide.
"""

import os

from ai_librarian.models import (
    CallEdge,
    ExtractedSymbol,
    ModuleImports,
)
from ai_librarian.parsing.base import (
    LanguageAdapter,
    ModuleHeader,
    ParseError,
    ParseResult,
    _node_text,
    register_adapter,
)

__all__ = ["CppAdapter", "merge_header_and_impl"]


def _resolve_file(file_path, package_root):
  """Resolve the on-disk file for the semantic backend.

  The adapter contract passes package-root-relative paths; the
  semantic backend needs an absolute path that exists on disk for
  include resolution. ``package_root`` (absolute workspace root,
  passed by the pipeline) is the anchor; without it, ``abspath``
  against the process cwd is the only option and a missing file
  surfaces as `FileNotFoundError` (cascade falls back to structural).
  """
  if package_root:
    candidate = os.path.join(package_root, file_path)
  else:
    candidate = os.path.abspath(file_path)
  if not os.path.exists(candidate):
    raise FileNotFoundError(file_path)
  return candidate


def _parse_enum_value(text, previous):
  """Explicit enumerator value when parseable, else previous + 1.

  Conservative C++ fallback: unparseable explicit values (nested
  expressions) continue sequentially; the signature keeps the
  verbatim expression so the context never lies.
  """
  try:
    return int(text, 0)
  except ValueError:
    return previous + 1 if previous is not None else 0


class _CppHeaderData:
  """Internal carrier for `_collect_header` results before wrapping."""

  __slots__ = ("import_lines", "using_directives", "constants", "symbols")

  def __init__(self, import_lines, using_directives, constants, symbols):
    self.import_lines = import_lines
    self.using_directives = using_directives
    self.constants = constants
    self.symbols = symbols


#: GOVERNING RULE (three-case include classification):
#:
#:   1. An include whose target exists in the package's own source
#:      tree (all paths registered relative to its include root at
#:      package-scan start) is a LOCAL/INTERNAL include.
#:   2. An include whose target exists under the toolchain's real
#:      system include directories is a SYSTEM include of a globally
#:      known package ("foo") — the LLM knows it; no indexing, no
#:      websearch.
#:   3. Found in neither place, it names an EXTERNAL package ("foo")
#:      that must be found and indexed.
#:
#: Case 1 is :meth:`CppAdapter.local_module_names`; case 2 is
#: :meth:`CppAdapter.is_builtin_import` against
#: ``ClangBackend.system_include_dirs()``; case 3 is the fallthrough.
#: Classification is by path *existence*, never by curated name lists.
#:
#: The set below is only the no-toolchain fallback: first segments of
#: bracket includes that name compiler-provided extension namespaces
#: (``bits/``, ``sys/``, ...). Their include dirs are famously stable
#: per compiler family, so a name-only degradation stays correct for
#: them when no clang binary is available for the real probe; every
#: platform name from the old ad-hoc tail ("sanitizer" through
#: "emscripten") is gone — those are decided by existence now, or
#: honestly case 3.
_COMPILER_INTERNAL_DIRS = frozenset((
    "ext",
    "bits",
    "sys",
    "gnu",
    "asm",
    "config",
    "debug",
    "experimental",
    "x86_64-linux-gnu",
))


@register_adapter
class CppAdapter(LanguageAdapter):
  """tree-sitter-cpp extractor; see module docstring for semantics.

  The semantic rescue cascade runs through ``self.rescue_fn`` — the
  hook the caller injected (constructor arg; the pipeline routes it
  through the spawned parse children, so this adapter never links
  libclang itself). There is no module-global fallback: without the
  hook, a suspect file silently degrades to its structural result
  (the documented fallback contract).

  The adapter also implements this language's import grammar for every
  downstream stage (see ``base.LanguageAdapter`` for the hook
  contract). C++ import strings are *include directives*, kept in
  written form (``<ext/stdio_filebuf.h>``, ``"core.h"``):

  * ``import_roots`` — for bracket includes, the first two path
    segments (``<nlohmann/detail/...>`` may anchor at ``nlohmann`` or
    ``nlohmann/detail``); for quoted includes, the whole body: they
    resolve *first* against the including file's own directory, so
    ``"detail/schema.hpp"`` is a sibling and a package-wide candidate
    check on the leading segment would silently misclassify.
  * ``BUILTIN_ROOTS`` — compiler-internal extension dirs (see
    :data:`_TOOLCHAIN_INCLUDE_DIRS` for the full decision trail);
    empty for quoted includes, which never name the toolchain.
  * ``normalize_root`` — inherited from the base class (lowercase +
    ``-``→``_``): matching is case-insensitive for every language in
    today's behavior; see the base-class note on the collision wart.
  * ``local_module_names`` — directory-prefix chains, so a quoted
    include ``"detail/base.h"`` matches the ``detail`` anchor and
    fmt's flat ``"core.h"`` matches the full path, INTERNAL before
    any package-wide check.
  * ``lane_key`` — the first non-empty root candidate, ``"cpp:"``-
    prefixed for include strings, so the websearch lane searches a
    *package* (the umbrella root) rather than one header file.
  * ``search_query`` — ``"<root> C++ library <apis>"``.
  * ``IMPORT_GROUPS`` — the ``cpp_system``/``cpp_local`` split:
    angle-bracket includes vs quoted includes. The grouping matters
    because the registry matches ecosystem headers like
    ``<boost/optional.hpp>`` while ``"geometry/shape.hpp"`` is
    package wiring — and the gate's ordering (local before registry)
    falls out of the *groups*, not the strings.
  """

  LANGUAGE_NAME = "cpp"
  EXTENSIONS = (".cpp", ".cc", ".cxx", ".hpp", ".hh", ".h", ".hxx")
  IMPORT_GROUPS = ("cpp_local", "cpp_system")
  MANIFEST_KINDS = ("cmake", "conanfile", "vcpkg")
  #: Name-only fallback for case 2 when no toolchain is probeable
  #: (see the module-level GOVERNING RULE comment).
  BUILTIN_ROOTS = _COMPILER_INTERNAL_DIRS

  def extract_file(self, file_path, content, package_root=None):
    """Extract symbols + includes from one C++ source file.

    Cascade: the fast structural (tree-sitter) parse runs first; only
    *suspect* results — a file whose real code yields zero symbols, or
    a parse carrying the bogus-``namespace``-function mark — are
    re-extracted through the libclang semantic backend (real
    preprocessor: macro-opened namespaces like ``FMT_BEGIN_NAMESPACE``
    resolve correctly there). Routing is a pure function of
    (path, content), so file stamps and ``dep_tree_hash`` stay stable
    run-to-run.
    """
    structural, tree, source_bytes = self._extract_structural(file_path, content)
    if not self._is_suspect(source_bytes, tree, structural.symbols):
      return structural
    try:
      target = _resolve_file(file_path, package_root)
      rescued = self.rescue_fn(target, content, package_root)
      if rescued is not None and rescued.symbols:
        return rescued
    except Exception:  # noqa: BLE001 — fallback is the documented contract
      pass
    return structural

  def resolve_backend(self, file_path, content):
    """Route C++ files through the cascade (see `extract_file`)."""
    structural, tree, source_bytes = self._extract_structural(file_path, content)
    if self._is_suspect(source_bytes, tree, structural.symbols):
      return "libclang"
    return "tree_sitter"

  @staticmethod
  def import_roots(raw_import):
    """Root anchor tokens for one include directive.

    Bracket includes resolve against system roots, where the first
    path segment is the anchoring package (``fmt/...`` → ``fmt``) —
    but several real trees (libstdc++, nlohmann) publish headers one
    level deeper (``bits/...``, ``nlohmann/detail/...``), so the
    second segment joins the candidate set, most specific first.
    Quoted includes resolve against the *including file's directory*
    first (``"detail/schema.hpp"`` is a sibling there), so only the
    whole body is a sound anchor.

    Returns:
      tuple[str, ...]: Sanitized candidates, most specific first;
      empty for a bracket include without a directory (``<vector>``),
      which names the language's own runtime and is therefore KNOWN
      without consulting any package index.
    """
    body = (raw_import[1:-1]
            if raw_import.startswith("<") else raw_import.strip('"')).strip()
    segments = [s for s in body.replace("\\", "/").split("/") if s and s != ".."]
    if not segments:
      return ()
    if raw_import.startswith("<") and len(segments) == 1:
      return ()
    candidates = [segments[0]]
    if raw_import.startswith("<") and len(segments) >= 2:
      candidates.append(segments[1])
    return tuple(candidates)

  @staticmethod
  def local_module_names(rel_path, package_root):
    """Case-1 anchors: every include-root-relative chain one file lives at.

    An include whose target exists in the package's own tree is LOCAL
    (three-case rule, case 1). Directives are written *include-root
    relative* — the layout ``fubar/include/foo/baz/bar.h`` is included
    as ``<foo/baz/bar.h>`` / ``"foo/baz/bar.h"`` because the compiler
    searches ``fubar/include`` — so the anchors must be registered
    include-root relative. Per file, the evidence available is the
    conventional ``include`` segment: the chains of the workspace
    relative path are registered (flat and ``<pkg>/...`` layouts), and
    when an ``include`` segment is present, additionally the chains of
    everything below it (``foo/baz/bar.h``, ``foo/baz``, ``foo``).

    Quoted includes additionally resolve against the including file's
    directory (``"detail/base.h"`` matches the ``detail`` prefix; fmt's
    flat ``"core.h"`` matches the full path itself; single-segment
    spellings resolve file-relative in
    :meth:`CppAdapter.resolve_file_relative`). Header *stems* are not
    anchors: the gate matches whole path segments only.
    """
    del package_root
    parts = rel_path.split("/")
    chains = {"/".join(parts[:depth]) for depth in range(1, len(parts) + 1)}
    for index, segment in enumerate(parts):
      if segment == "include" and index < len(parts) - 1:
        tail = parts[index + 1:]
        chains.update("/".join(tail[:depth]) for depth in range(1, len(tail) + 1))
    return chains

  @staticmethod
  def resolve_file_relative(raw_import, including_rel):
    """Resolve a bare include spelling against the including directory.

    The C preprocessor's quote form searches the including file's
    directory *first*, then the include path. The adapter records
    quoted includes stripped to their bare path, so a single-segment
    spelling (``exception_translation.h`` inside ``detail/class.h``)
    is file-relative and resolves to ``detail/exception_translation.h``
    — a path the gate's workspace-root anchor ladder can never match
    (its anchors are whole segments of workspace-relative paths).
    Bracket includes keep their ``<...>`` form and multi-segment
    quoted spellings (``detail/common.h``) are workspace-root wiring;
    neither is file-relative and both return ``None``.
    """
    if raw_import.startswith("<"):
      return None
    body = raw_import.replace("\\", "/")
    if not body or ".." in body.split("/") or "/" in body:
      return None
    directory = including_rel.rsplit("/", 1)[0] if "/" in including_rel else ""
    if not directory:
      return None
    return f"{directory}/{body}"

  @staticmethod
  def is_builtin_import(raw_import, roots, system_dirs=None):
    """Case 2: bracket include whose target exists under system dirs.

    The include search path is bracket-only (quoted form searches the
    including file's directory first), so quoted includes are never
    system — however similarly they name the same files. Existence is
    checked against ``system_dirs`` (the real toolchain probe from
    ``ClangBackend.system_include_dirs()``) at *every path depth*:
    whatever resolves under a real system dir is system — an
    ``<eigen3/Eigen/...>`` on a host where the distro installed Eigen
    into ``/usr/include/eigen3`` is case 2 by construction, and the
    registry ladder usually claims such known ecosystems even earlier.

    ``system_dirs=None`` falls back to the compiler-internal *name*
    set (:data:`_COMPILER_INTERNAL_DIRS`) — the no-toolchain
    degradation, matching the old behavior for compiler namespaces.
    """
    if not raw_import.startswith("<") or not roots:
      return False
    if not system_dirs:
      return roots[0] in _COMPILER_INTERNAL_DIRS
    for root in roots:
      for directory in system_dirs:
        if os.path.isdir(os.path.join(directory, root)):
          return True
    return False

  @staticmethod
  def lane_key(raw_import):
    """First non-empty root candidate, prefixed for include strings.

    Python verdict keys and lanes are bare dotted names; C++ lane keys
    carry the ``"cpp:"`` prefix (see the ``python:``/``cpp:`` verdict-key
    convention in the pipeline module docstring) so a single key space
    never confuses a header include with a same-named Python package.
    """
    roots = CppAdapter.import_roots(raw_import)
    for root in roots:
      if root:
        return f"cpp:{root}"
    return f"cpp:{raw_import}"

  @staticmethod
  def search_query(root, apis):
    """Websearch query for one unresolvable external dependency.

    ``root`` is the lane key (see :meth:`lane_key`), so the ``"cpp:"``
    prefix is stripped before the package name reaches the query —
    websearching a package named ``cpp:eigen3`` would find nothing.
    """
    lane_root = root[4:] if root.startswith("cpp:") else root
    return f"{lane_root} C++ library {' '.join(apis[:3])}".strip()

  @staticmethod
  def search_api_query(root, api_name):
    """Targeted per-API query; strips the ``cpp:`` lane prefix.

    ``root`` is the lane key (see :meth:`lane_key`), so the ``"cpp:"``
    prefix is stripped before the package name reaches the query —
    websearching a package named ``cpp:eigen3`` would find nothing.
    """
    lane_root = root[4:] if root.startswith("cpp:") else root
    return f"{lane_root} C++ {api_name} reference documentation"

  def _extract_structural(self, file_path, content):
    """Structural (tree-sitter) extraction for one file.

    Returns:
      (ParseResult, tree, source_bytes): the tree is returned alongside
      the result so the cascade can cheaply re-inspect it for the
      mis-parse signals without a second parse.
    """
    # Deferred import: the C-extension load costs ~10ms and parsing/ is
    # imported by tools that never parse.
    from tree_sitter import Language, Parser

    parser = Parser(Language(_LANGUAGE.value))
    # Adapters operate on bytes end-to-end: tree-sitter node spans index
    # into the raw byte buffer, so slicing text is O(1) with no copies.
    source_bytes = content.encode("utf-8")
    try:
      tree = parser.parse(source_bytes)
    except Exception as exc:  # pragma: no cover - defensive
      raise ParseError(f"The tree-sitter parser failed on {file_path}: {exc}") from exc

    root = tree.root_node
    symbols = []
    self._walk(root, source_bytes, file_path, "", symbols)
    header = self._collect_header(root, source_bytes, file_path)
    result = ParseResult(
        symbols=symbols + header.symbols,
        module_imports=self._extract_includes(root, source_bytes),
        module_header=ModuleHeader(
            import_lines=header.import_lines,
            using_directives=header.using_directives,
            constants=header.constants,
        ),
    )
    return result, tree, source_bytes

  def _is_suspect(self, source_bytes, tree, symbols):
    """Cascade trigger: cheap structural signals only.

    Macro-opened namespaces corrupt the structural parse in two
    distinct ways — catch both:
      * **total loss**: a non-empty file yields zero symbols;
      * **partial loss**: the mis-read leaves a bogus
        ``function_definition`` whose declarator is the bare macro
        token (``namespace``) — never valid C++, and swallowed
        namespaces are the observable cost (fmt's ``args.h`` shape).
    """
    if not symbols and self._has_code_line(source_bytes):
      return True
    return self._has_bogus_namespace_function(tree.root_node, source_bytes)

  @staticmethod
  def _has_code_line(source_bytes):
    """A non-comment, non-preprocessor code line exists."""
    for line in source_bytes.decode("utf-8", errors="replace").splitlines():
      stripped = line.strip()
      if not stripped or stripped.startswith(("//", "#", "*", "/*", " *")):
        continue
      if stripped in ("{", "}", ");"):
        continue
      return True
    return False

  def _has_bogus_namespace_function(self, root, source_bytes):
    """A function mis-named ``namespace`` — the macro mis-parse mark."""
    if root.type == "ERROR":
      return True
    for child in root.children:
      if child.type == "function_definition":
        declarator = child.child_by_field_name("declarator")
        if (declarator is not None and declarator.type == "identifier" and
            _node_text(declarator, source_bytes).strip() == "namespace"):
          return True
      if self._has_bogus_namespace_function(child, source_bytes):
        return True
    return False

  # -- module header --------------------------------------------------------

  def _collect_header(self, module_node, source, file_path, namespace=""):
    """Module-scope context + namespace-scope C++ constant symbols.

    `using namespace std;` is recorded verbatim as context — never
    resolved (bare-name attribution would need a compile database);
    it changes what unqualified names mean, not the include graph.
    constants (namespace-scope const/constexpr, value `#define`s,
    enum enumerators) become searchable ExtractedSymbols of kind
    "global" -- the kind encodes scope, not constness.
    """
    import_lines = []
    using_directives = []
    constant_symbols = []
    constant_pairs = []
    for node in module_node.named_children:
      if node.type == "preproc_include":
        import_lines.append(_node_text(node, source).strip())
      elif node.type == "preproc_def":
        symbol, pair = self._extract_define(node, source, file_path)
        if symbol is not None:
          constant_symbols.append(symbol)
          constant_pairs.append(pair)
      elif node.type in ("using_directive", "using_declaration",
                         "namespace_alias_definition"):
        # `using namespace std;` is name injection, not a dependency:
        # recorded verbatim, never resolved or classified.
        using_directives.append(_node_text(node, source).strip())
      elif node.type == "namespace_definition":
        body = node.child_by_field_name("body")
        if body is not None:
          name_node = node.child_by_field_name("name")
          nested_ns = namespace
          if name_node is not None:
            nested_ns = f"{namespace}{_node_text(name_node, source).strip()}::"
          nested = self._collect_header(body, source, file_path, namespace=nested_ns)
          constant_symbols.extend(nested.symbols)
          constant_pairs.extend(nested.constants)
      elif node.type in ("declaration", "type_definition"):
        # "type_definition" is how tree-sitter-cpp spells `enum class`.
        for symbol, pair in self._declaration_constants(node,
                                                        source,
                                                        file_path,
                                                        namespace=namespace):
          constant_symbols.append(symbol)
          constant_pairs.append(pair)
      elif node.type == "enum_specifier":
        # Bare `enum X {...}` at namespace scope, not inside a
        # declaration.
        enum_symbols, enum_pairs = self._enum_constants(node,
                                                        source,
                                                        file_path,
                                                        namespace=namespace)
        constant_symbols.extend(enum_symbols)
        constant_pairs.extend(enum_pairs)
    return _CppHeaderData(
        import_lines=import_lines,
        using_directives=using_directives,
        constants=constant_pairs,
        symbols=constant_symbols,
    )

  def _declaration_constants(self, node, source, file_path, namespace=""):
    """Constant symbols from one namespace-scope declaration.

    Handles const/constexpr variable bindings (requires an init
    declarator), enum declarations (each enumerator becomes a
    constant), and skips function prototypes / plain extern
    declarations (no value binding).
    """
    enum_node = next((c for c in node.named_children if c.type == "enum_specifier"),
                     None)
    if enum_node is not None:
      return self._enum_constants(enum_node, source, file_path, namespace)
    declarator = node.child_by_field_name("declarator")
    type_node = node.child_by_field_name("type")
    if declarator is None or type_node is None:
      return []
    declaration_text = _node_text(node, source)
    if ("const" not in _node_text(type_node, source) and
        "const" not in declaration_text[:32]):
      # Non-const variable bindings and prototypes are not constants.
      return []
    name_node = declarator
    init_node = declarator.child_by_field_name("value")
    if name_node.type == "init_declarator":
      inner = name_node.child_by_field_name("declarator")
      init_node = name_node.child_by_field_name("value")
      name_node = inner
    if name_node is None or init_node is None:
      return []
    name = _node_text(name_node, source).strip()
    if not name or "(" in name:
      return []
    qualified = self._qualified_name(namespace, name)
    signature = " ".join(declaration_text.split())
    if len(signature) > 120:
      signature = signature[:117] + "..."
    symbol = ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind="global",
        qualified_name=qualified,
        signature=signature,
        relative_path=file_path,
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        ast_hash=self.normalized_hash(node, source),
        docstring="",
        # The binding is the content; has_body=False is for
        # declaration-only functions/methods.
        has_body=True,
    )
    preview = " ".join(_node_text(init_node, source).split())
    if len(preview) > 80:
      preview = preview[:77] + "..."
    return [(symbol, (name, preview))]

  def _enum_constants(self, node, source, file_path, namespace=""):
    """Enumerators of one enum declaration -> constant symbols.

    Values fall back to C++ semantics (sequential from 0) when no
    explicit `= value` is written.
    """
    constants = []
    pairs = []
    last_value = None
    enumerator_list = next(
        (c for c in node.named_children if c.type == "enumerator_list"), None)
    if enumerator_list is None:
      return constants, pairs
    type_node = next((c for c in node.named_children if c.type == "type_identifier"),
                     None)
    enum_type = _node_text(type_node, source).strip() if type_node else ""
    for child in enumerator_list.named_children:
      if child.type != "enumerator":
        continue
      # enumerator fields are unnamed in the tree-sitter-cpp grammar:
      # children are [identifier, (number_literal | expression)].
      members = child.named_children
      name_node = members[0] if members else None
      value_node = members[1] if len(members) > 1 else None
      if name_node is None:
        continue
      name = _node_text(name_node, source).strip()
      qualified = self._qualified_name(namespace, name)
      if value_node is not None:
        value_text = _node_text(value_node, source).strip()
        last_value = _parse_enum_value(value_text, last_value)
      else:
        value_text = str(0 if last_value is None else last_value + 1)
        last_value = int(value_text)
      label = f"{enum_type}::{name}" if enum_type else name
      constants.append(
          ExtractedSymbol(
              symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                       qualified_name=qualified),
              kind="global",
              qualified_name=qualified,
              signature=f"const {label} = {value_text}",
              relative_path=file_path,
              start_line=child.start_point[0] + 1,
              end_line=child.end_point[0] + 1,
              ast_hash=self.normalized_hash(child, source),
              docstring="",
              has_body=True,
          ))
      pairs.append((name, value_text))
    return constants, pairs

  def _extract_define(self, node, source, file_path):
    """A value `#define` -> one constant symbol.

    Function-like macros (they carry a parameter list) are skipped:
    they expand to expressions with argument semantics, not values.
    """
    name_node = node.child_by_field_name("name")
    value_node = node.child_by_field_name("value")
    if name_node is None or value_node is None:
      return None, None
    name = _node_text(name_node, source).strip()
    if not name:
      return None, None
    signature = " ".join(_node_text(node, source).split())
    if len(signature) > 120:
      signature = signature[:117] + "..."
    symbol = ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="", qualified_name=name),
        kind="global",
        qualified_name=name,
        signature=signature,
        relative_path=file_path,
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        ast_hash=self.normalized_hash(node, source),
        docstring="",
        has_body=True,
    )
    preview = " ".join(_node_text(value_node, source).split())
    if len(preview) > 80:
      preview = preview[:77] + "..."
    return symbol, (name, preview)

  # -- include extraction --------------------------------------------------

  def _extract_includes(self, module_node, source):
    """Split includes into system (angle) and local (quoted).

    The split matters because KnownEcosystemRegistry (Phase 3) matches
    ecosystem headers like ``<vector>`` / ``<boost/optional.hpp>``,
    while ``"geometry/shape.hpp"`` is package wiring.
    """
    system, local = [], []
    for node in module_node.named_children:
      if node.type != "preproc_include":
        continue
      path_node = node.named_children[0]
      path = _node_text(path_node, source).strip()
      if path_node.type == "system_lib_string":
        system.append(path)
      elif path_node.type == "string_literal":
        # Strip the quotes but keep the path verbatim.
        path = path.strip('"')
        local.append(path)
    return ModuleImports.build(imports={"cpp_system": system, "cpp_local": local})

  # -- symbol extraction ----------------------------------------------------

  def _walk(self, node, source, file_path, namespace, out):
    """Depth-first walk emitting ExtractedSymbols into ``out``.

    Args:
      node: tree-sitter node to walk (usually translation_unit or a
        namespace/extern body).
      source: Raw source bytes the node indexes into.
      file_path: Package-root-relative path of the file.
      namespace: Qualified namespace prefix accumulated so far
        ("" for file scope, "geometry" inside ``namespace geometry``).
      out: List to append ExtractedSymbols to.
    """
    for child in node.named_children:
      if child.type == "namespace_definition":
        # Anonymous namespaces (``namespace { ... }``) have no name
        # field; they contribute no namespace prefix. Named ones read
        # the identifier and push it onto the qualified prefix.
        name_node = child.child_by_field_name("name")
        if name_node is None:
          self._walk(child.child_by_field_name("body"), source, file_path, namespace,
                     out)
          continue
        name = _node_text(name_node, source)
        self._walk(child.child_by_field_name("body"), source, file_path,
                   f"{namespace}{name}::", out)
      elif child.type == "function_definition":
        symbol = self._function_symbol(child, source, file_path, namespace)
        if symbol is not None:
          out.append(symbol)
      elif child.type == "template_declaration":
        # Primary template only: specializations are separate
        # declarations with the same name and would explode the symbol
        # count for no discovery value.
        for inner in child.named_children:
          if inner.type == "function_definition":
            symbol = self._function_symbol(inner, source, file_path, namespace)
            if symbol is not None:
              out.append(symbol)
          elif inner.type in ("class_specifier", "struct_specifier"):
            # Template classes/structs: the primary template is a real
            # discovery target (fmt/nlohmann style headers are mostly
            # template classes). Specializations share the name and are
            # disambiguated downstream like overloads.
            self._class_symbol(inner, source, file_path, namespace, out)
      elif child.type in ("class_specifier", "struct_specifier"):
        self._class_symbol(child, source, file_path, namespace, out)
      elif child.type in ("preproc_ifdef", "preproc_if", "preproc_else",
                          "preproc_elif"):
        # Include guards and conditional blocks wrap the real body of
        # virtually every real-world header; descend without changing
        # the namespace context (condition identifiers inside hit no
        # branch and are ignored).
        self._walk(child, source, file_path, namespace, out)
      # Free-function *declarations* (prototypes in headers) and pure
      # field declarations are recorded by _class_symbol; nothing to do
      # at this level.
      # (no else: other node kinds are not discovery targets)

  def _qualified_name(self, namespace, name):
    return f"{namespace}{name}" if namespace else name

  def _function_symbol(self, node, source, file_path, namespace):
    """Build one ExtractedSymbol for a function_definition node."""
    declarator = node.child_by_field_name("declarator")
    # Reference-returning functions (``tp& operator/=(...)``) wrap the
    # function_declarator in a reference/pointer declarator; unwrap so
    # operator overloads are not dropped by the type check below.
    while declarator.type in ("reference_declarator", "pointer_declarator"):
      declarator = next(
          (c for c in declarator.children if c.type == "function_declarator"),
          declarator)
      if declarator.type != "function_declarator":
        break
    if declarator.type == "function_declarator":
      name_node = declarator.child_by_field_name("declarator")
      if name_node is None:
        # Function pointers/arrays: no simple name; skip discovery.
        return None
      class_member = False
      if name_node.type == "qualified_identifier":
        # Out-of-line member definition: ``Shape::helper``. The symbol
        # belongs to the class, not the file's namespace scope; the
        # qualified name keeps the class prefix.
        name = _node_text(name_node, source)
        if "::" not in name:
          # Friend declaration whose class-name return type parses as
          # part of the qualified identifier (tree-sitter ambiguity
          # when the return type is long): ``friend json_pointer
          # operator/(...)``. The class prefix is a type name, not a
          # scope: the real function name is the trailing
          # ``operator/``-style token, and the symbol stays a free
          # function in the file's namespace.
          name = self._qualified_name(namespace, name.rsplit(maxsplit=1)[-1])
        else:
          class_member = True
          class_prefix, method_name = name.rsplit("::", 1)
      else:
        name = self._qualified_name(namespace, _node_text(name_node, source))
    else:
      return None
    params = declarator.child_by_field_name("parameters")
    # Whitespace-normalized signature (rationale in PythonAdapter).
    signature = f"{name}{' '.join(_node_text(params, source).split())}"
    # Separator rule (consistent with PythonAdapter): ``::`` joins
    # namespaces, ``.`` joins class members. Whether ``A::b`` is a
    # *member* or a *namespaced free function* is not visible in the
    # string — it is visible in the name node's grammar type: a
    # qualified_identifier is ``Class::method`` (member), a plain
    # identifier carrying a namespace prefix is a free function. This
    # is why _walk passes the name node type through, not just text.
    if class_member:
      qualified = f"{class_prefix}.{method_name}"
      kind = "method"
      parent_id = ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=class_prefix)
    else:
      qualified = name
      kind = "function"
      parent_id = None
    return ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind=kind,
        qualified_name=qualified,
        signature=signature,
        relative_path=file_path,
        # tree-sitter rows are 0-based; spans are 1-based inclusive.
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        ast_hash=self.normalized_hash(node, source),
        docstring="",
        # Dangling parent ids are tolerated: Phase 3 resolves them
        # against the package symbol table (the class may live in the
        # header file, not this one).
        parent_symbol_id=parent_id,
        calls=tuple(self._collect_calls(node, source)),
        keywords=self._keywords(declarator, source),
    )

  def _class_symbol(self, node, source, file_path, namespace, out):
    """Build the class/struct ExtractedSymbol plus its in-class methods."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
      return  # anonymous struct/union: nothing to discover by name
    # Namespace qualifier stays ``::``; members use ``.`` so the class
    # and its methods share one separator scheme with PythonAdapter.
    # _walk accumulates namespace with a trailing ``::`` so a plain
    # concatenation is correct here.
    name = f"{namespace}{_node_text(name_node, source)}"
    kind = "struct" if node.type == "struct_specifier" else "class"
    class_symbol = ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="", qualified_name=name),
        kind=kind,
        qualified_name=name,
        signature=name,
        relative_path=file_path,
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        ast_hash=self.normalized_hash(node, source),
        docstring="",
        keywords=(),
    )
    out.append(class_symbol)
    body = node.child_by_field_name("body")
    if body is None:
      return
    for child in body.named_children:
      if child.type in ("function_definition", "friend_declaration"):
        # A friend definition (``friend tp operator/(...)``) nests its
        # function_definition one level down; the declared symbol is a
        # free function of the enclosing namespace, not a class member.
        fn = child
        is_friend = child.type == "friend_declaration"
        if is_friend:
          fn = next(
              (c for c in child.named_children if c.type == "function_definition"),
              None)
          if fn is None:
            continue  # friend declaration without a definition
        # Member definitions carry no namespace prefix (the class name
        # supplies it); friend definitions are free functions of the
        # enclosing namespace, so they get the real prefix.
        method = self._function_symbol(fn, source, file_path,
                                       namespace if is_friend else "")
        if is_friend:
          if method is not None:
            out.append(method)
          continue
        if method is not None:
          # In-class definitions: nest under the class and mark
          # ``inline``; spans coincide (decl == def).
          out.append(
              method._replace_cooked(
                  kind="method",
                  qualified_name=f"{name}.{method.qualified_name}",
                  symbol_id=ExtractedSymbol.make_symbol_id(
                      package_id="", qualified_name=f"{name}.{method.qualified_name}"),
                  parent_symbol_id=class_symbol.symbol_id,
                  keywords=method.keywords + ("inline",),
              ))
      elif child.type == "field_declaration":
        # Body-less declarations (``virtual double area() const = 0;``,
        # ``= default``/``= delete``): record as method *declarations*
        # so the header/impl merge can attach the out-of-line body.
        for declarator in child.children_by_field_name("declarator"):
          if declarator.type == "function_declarator":
            name_node2 = declarator.child_by_field_name("declarator")
            if name_node2 is None:
              continue
            method_name = _node_text(name_node2, source)
            qualified = f"{name}.{method_name}"
            params = declarator.child_by_field_name("parameters")
            # Whitespace-normalized signature (rationale in PythonAdapter).
            signature = f"{method_name}{' '.join(_node_text(params, source).split())}"
            out.append(
                ExtractedSymbol(
                    symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                             qualified_name=qualified),
                    kind="method",
                    qualified_name=qualified,
                    signature=signature,
                    relative_path=file_path,
                    start_line=child.start_point[0] + 1,
                    end_line=child.end_point[0] + 1,
                    ast_hash=self.normalized_hash(child, source),
                    docstring="",
                    parent_symbol_id=class_symbol.symbol_id,
                    keywords=self._keywords(declarator, source),
                    # Body-less by construction: this is a declaration.
                    has_body=False,
                ))

  def _keywords(self, declarator_node, source):
    """Specifiers worth surfacing (``const``, ``override``, ``static``...).

    tree-sitter attaches ``type_qualifier``/``virtual_function_specifier``
    nodes alongside the declarator; we collect their text from the
    surrounding function/declaration node rather than trying to
    enumerate field names, which differ per grammar version.
    """
    keywords = []
    parent = declarator_node.parent
    if parent is None:
      return tuple(keywords)
    for child in parent.named_children:
      if child.type in ("type_qualifier", "virtual_function_specifier",
                        "storage_class_specifier"):
        keywords.append(_node_text(child, source).strip())
    return tuple(sorted(keywords))

  def _collect_calls(self, node, source):
    """Record call sites inside the function body.

    Shapes classified here (see module docstring for why receivers stay
    evidence rather than edges):
      ``helper()``          -> plain
      ``obj.method()``      -> attribute
      ``ns::fn()``          -> namespace (callee keeps full ``ns::fn``)
      ``Class::static_fn()``-> namespace
      ``fn<T>()``           -> plain (template arguments are dropped)
    """
    calls = []
    body = node.child_by_field_name("body")
    if body is None:
      return calls
    stack = [body]
    while stack:
      current = stack.pop()
      for child in current.named_children:
        if child.type == "call_expression":
          calls.append(self._classify_call(child, source))
        stack.append(child)
    return calls

  def _classify_call(self, call_node, source):
    """Map one call_expression to a CallEdge with the right call_kind."""
    callee = call_node.child_by_field_name("function")
    callee_text = _node_text(callee, source).strip()
    if callee.type == "field_expression":
      receiver = _node_text(callee.child_by_field_name("argument"), source).strip()
      method = _node_text(callee.child_by_field_name("field"), source).strip()
      return CallEdge(receiver=receiver, callee_name=method, call_kind="attribute")
    if callee.type == "qualified_identifier":
      # ``ns::fn`` or ``Class::static_fn`` — keep the full text as
      # callee_name; the Phase 3 gate decides package-internal vs external.
      return CallEdge(callee_name=callee_text, call_kind="namespace")
    # Template call ``fn<T>()``: callee is a template_function node whose
    # name field is the plain identifier — strip the ``<...>`` suffix.
    if callee.type == "template_function":
      name = _node_text(callee.child_by_field_name("name"), source)
      return CallEdge(callee_name=name, call_kind="plain")
    return CallEdge(callee_name=callee_text, call_kind="plain")


class _Language:
  """Lazy tree-sitter Language loader; keeps import cost off module load."""

  def __init__(self):
    self._loaded = None

  @property
  def value(self):
    if self._loaded is None:
      import tree_sitter_cpp

      self._loaded = tree_sitter_cpp.language()
    return self._loaded


_LANGUAGE = _Language()


def merge_header_and_impl(parse_results):
  """Pair header declarations with out-of-line definitions.

  C++ convention splits a symbol across files: the class/inline
  declaration lives in ``shape.hpp``, the body in ``shape.cpp``. This
  function folds such pairs into a single ExtractedSymbol:

  * ``coordinates`` → the definition (the body fetch_symbol_source shows),
  * ``decl_coordinates`` → the header declaration,
  * the class's own symbol keeps the header span (its declaration *is*
    its definition for discovery purposes).

  Args:
    parse_results: List of ParseResult, one per file, from CppAdapter.

  Returns:
    list[ExtractedSymbol]: Merged symbol list (order: input order,
    definition files first at package level; callers sort by symbol_id).
  """
  method_decls = {}  # qualified_name -> ExtractedSymbol (header decl)
  method_defs = {}  # qualified_name -> ExtractedSymbol (definition)
  for result in parse_results:
    for symbol in result.symbols:
      if symbol.kind != "method":
        continue
      if symbol.has_body:
        method_defs.setdefault(symbol.qualified_name, symbol)
      else:
        method_decls.setdefault(symbol.qualified_name, symbol)
  merged_symbols = []
  for result in parse_results:
    kept = []
    for symbol in result.symbols:
      if symbol.kind == "method" and not symbol.has_body:
        if symbol.qualified_name in method_defs:
          continue  # the definition's record carries the merged form
      kept.append(symbol)
    merged_symbols.extend(kept)
  # Second pass: attach decl spans to surviving definitions.
  final = []
  for symbol in merged_symbols:
    if symbol.kind == "method" and symbol.has_body:
      decl = method_decls.get(symbol.qualified_name)
      if decl is not None:
        symbol = symbol._replace_cooked(decl_coordinates=(decl.relative_path,
                                                          decl.start_line,
                                                          decl.end_line))
    final.append(symbol)
  return final
