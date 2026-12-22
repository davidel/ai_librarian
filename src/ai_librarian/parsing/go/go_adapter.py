"""Language adapter for Go sources (``.go``).

Extracts package-file symbols — functions, methods (qualified
``Recv.Method``), types (struct, interface, alias, and defined types),
top-level consts and vars — plus import declarations flattened to
module paths. Go's flat package scope keeps the walk simple: no
overloads, no header/impl split, no preprocessor; a symbol is declared
exactly once, in one file, which is why this adapter runs in-process
(``WORKER_KIND is None``) with tree-sitter-go alone.

Naming model

  * qualified names are the package's import path prefix (from
    ``go.mod``) plus the file's directory suffix plus the symbol name —
    ``github.com/org/repo/util::greet`` style ``/``-joined paths with
    ``::`` separating the package from the symbol;
  * methods are qualified through their receiver type
    (``...pkg::Config.Run``), mirroring call sites: Go reaches a method
    through the type, not the file.

Imports flatten to the written module path verbatim (case-sensitive —
Go paths are). The resolution ladder gets widening prefixes
longest-first; stdlib detection keys on Go's standard-library package
set; intra-package wiring resolves against the module's own directory
tree (``import_roots`` prefix rung), no file-relative grammar exists.
"""

import os

from ai_librarian.models import CallEdge, ExtractedSymbol, ModuleImports
from ai_librarian.parsing.base import (
    LanguageAdapter,
    ModuleHeader,
    ParseError,
    ParseResult,
    _node_text,
)
from ai_librarian.parsing.comments import normalize_cpp_comment, preceding_block
from ai_librarian.parsing.go.gomod import go_dependency_names, go_module_path

__all__ = ["GoAdapter", "GO_BUILTIN_ROOTS"]

#: Packages shipped with the Go toolchain and importable without a
#: ``require`` entry. The canonical stdlib set for the current stable
#: line; curated like every other ecosystem allowlist.
GO_BUILTIN_ROOTS = frozenset((
    "archive",
    "bufio",
    "bytes",
    "cmp",
    "compress",
    "container",
    "context",
    "crypto",
    "database",
    "debug",
    "embed",
    "encoding",
    "errors",
    "expvar",
    "flag",
    "fmt",
    "go",
    "hash",
    "html",
    "image",
    "index",
    "io",
    "iter",
    "log",
    "maps",
    "math",
    "mime",
    "net",
    "os",
    "path",
    "plugin",
    "reflect",
    "regexp",
    "runtime",
    "slices",
    "sort",
    "strconv",
    "strings",
    "structs",
    "sync",
    "syscall",
    "testing",
    "text",
    "time",
    "unicode",
    "unique",
    "unsafe",
))

#: Top-level declaration nodes extracted as symbols (name field required).
_DECLARATION_TYPES = (
    "const_declaration",
    "function_declaration",
    "method_declaration",
    "type_declaration",
    "var_declaration",
)

#: Node kinds mapped to the index's symbol ``kind`` vocabulary.
_KIND_BY_NODE = {
    "function_declaration": "function",
    "method_declaration": "function",
}

#: Node kinds recorded with a ``signature`` (type surface, no kind row).
_TYPE_SPEC_KINDS = {
    "interface_type": "interface",
    "struct_type": "struct",
}


class _Grammar:
  """Lazy tree-sitter Language loader; keeps import cost off module load."""

  def __init__(self):
    self._loaded = None

  @property
  def value(self):
    if self._loaded is None:
      import tree_sitter_go

      self._loaded = tree_sitter_go.language()
    return self._loaded


_LANGUAGE = _Grammar()


class GoAdapter(LanguageAdapter):
  """tree-sitter-go extractor; see module docstring for semantics."""

  LANGUAGE_NAME = "go"
  EXTENSIONS = (".go",)
  #: ModuleImports group key for this language's raw import spellings.
  IMPORT_GROUPS = ("go",)
  MANIFEST_KINDS = ("go_mod",)
  BUILTIN_ROOTS = GO_BUILTIN_ROOTS
  #: In-process structural walk (Python-style): no spawned worker —
  #: tree-sitter-go only.
  WORKER_KIND = None

  def __init__(self, package_root, parse_ctx=None):
    super().__init__(package_root, parse_ctx)
    self._module_path = go_module_path(package_root)
    self._deps = go_dependency_names(package_root)

  def lane_key(self):
    """``go:<last element of the module path>`` (directory fallback)."""
    name = self._module_path
    if name:
      name = name.rsplit("/", 1)[-1]
    else:
      name = os.path.basename(self.package_root)
    return f"go:{name}"

  @staticmethod
  def owns_lane_key(key):
    """Whether ``key`` is this lane's namespace (prefix-owned).

    Class-level hook (the lane decoder consults every registered
    adapter class), so no instance binding. ``go:`` never collides
    with Python's dotted bare roots.
    """
    return isinstance(key, str) and key.startswith("go:")

  @staticmethod
  def is_builtin_import(raw_import, roots, system_dirs=None):
    """Whether one import path names a standard-library package.

    Only the first path segment is consulted: ``net/http`` and ``net``
    both root at ``net``. Relative imports (``./x``, ``../x``) are
    lane-internal by construction, never builtins.
    """
    del system_dirs
    head = raw_import.split("/")[0]
    if head in (".", ".."):
      return False
    return head in GoAdapter.BUILTIN_ROOTS or bool(
        roots) and roots[0] in GoAdapter.BUILTIN_ROOTS

  @staticmethod
  def import_roots(raw_import):
    """Ladder anchors for one import path.

    Widening prefixes, longest first (``net/http/httputil`` →
    ``net/http/httputil``, ``net/http``, ``net``): an import path names
    a package prefix plus the package directory, and the gate's local
    ladder matches at whichever prefix the workspace actually contains.
    Verbatim, case-sensitive — Go import paths are.
    """
    parts = [p for p in raw_import.split("/") if p]
    return tuple("/".join(parts[:i]) for i in range(len(parts), 0, -1))

  @staticmethod
  def normalize_root(root):
    """Verbatim (Go import paths are case-sensitive; no lowering)."""
    return root

  def detect_import_roots(self, package_root):
    """Detect the package's importable root: its own module path.

    Evidence (manifest provenance, like the JS ``package.json`` name):
    the ``module`` line of go.mod is what
    ``import "github.com/org/repo/util"`` spellings from dependent
    packages resolve against. Without a manifest the directory name
    derives the root (``"derived"``). No source-tree scan: a Go module
    exports exactly one root — itself.
    """
    module = go_module_path(package_root)
    if module:
      return ((module,), "manifest")
    return ((os.path.basename(package_root),), "derived")

  def module_prefix(self, file_path):
    """Import-path prefix for one file: module path + directory parts.

    ``util/greet.go`` in a module ``github.com/org/repo`` prefixes
    ``github.com/org/repo/util``; files at the module root prefix the
    module path itself. Without a go.mod the directory name stands in
    (single-package snapshot layout).
    """
    directory = os.path.dirname(file_path.replace(os.sep, "/"))
    if self._module_path:
      base = self._module_path
    else:
      base = os.path.basename(self.package_root)
    if not directory or directory == ".":
      return base
    return f"{base}/{directory}"

  def local_module_names(self, rel_path, package_root):
    """Import-path anchors one ``.go`` file contributes (gate ladder).

    The file's own import-path prefix (module path + its directory
    parts, ``util/greet.go`` in module ``demo-go`` → ``demo-go/util``)
    plus every ancestor chain (``demo-go``) — the same widening the
    Go import ladder uses in reverse: a sibling file's
    ``import "demo-go/util"`` matches at the declared anchor.
    Rootless single-package snapshots (no go.mod) contribute the
    directory name the same way ``module_prefix`` derives one.
    """
    del package_root
    prefix = self.module_prefix(rel_path)
    if not prefix:
      return ()
    segments = prefix.split("/")
    anchors = []
    for depth in range(len(segments), 0, -1):
      anchors.append("/".join(segments[:depth]))
    return tuple(anchors)

  def include_candidates(self, raw_import, including_rel, include_dirs):
    """No include-dir grammar: Go imports resolve by path prefix only.

    The widening-prefix ladder (``import_roots``) applies; nothing is
    returned here so import paths are never misread as file paths.
    """
    del raw_import, including_rel, include_dirs
    return ()

  def resolve_file_relative(self, raw_import, including_rel):
    """No file-relative grammar: Go has no relative import form."""
    del raw_import, including_rel
    return None

  def session_import_groups(self, raw_imports):
    """Raw spellings under the single ``go`` group.

    The structural walk records each import's module path verbatim in
    one group; the session path must agree so the gate sees identical
    strings from either path (this adapter is in-process,
    WORKER_KIND is ``None``, but the hook keeps the contract explicit).
    """
    return {"go": list(raw_imports)}

  @staticmethod
  def search_query(root, apis):
    """Websearch query for one unresolvable external dependency.

    Args:
      root: Lane key (``go:<name>``).
      apis: First few API names used from the module, verbatim.

    Returns:
      str: ``"{root} go module {apis} reference documentation"`` —
    naming the language disambiguates generic package names the way
    the other adapters' queries do.
    """
    used = " ".join(list(apis)[:3])
    return f"{root} go module {used} reference documentation"

  @staticmethod
  def search_api_query(root, api_name):
    """Targeted websearch query for one used API of a root.

    Per-API lane query shape: ``"{root} go {api} reference
    documentation"`` — one API per search so the top hit documents
    that API, not the module at large.
    """
    return f"{root} go {api_name} reference documentation"

  @staticmethod
  def interpretation(record, package):
    """Import snippet derived from the symbol's qualified name.

    The dotted-prefix path of the qualified name becomes a Go import
    (``import "github.com/org/repo/util"``); the leaf symbol is the
    reference. Root-level symbols import the module itself.
    """
    qualified_name = record.get("qualified_name") or ""
    if "::" not in qualified_name:
      return None
    package_path, _, leaf = qualified_name.rpartition("::")
    if not package_path:
      return None
    return {
        "kind": "go",
        "snippet": f'import "{package_path}"',
        "symbol_ref": f"{package_path}.{leaf}",
        "origin": "local",
    }

  def parse(self, files):
    """Batch parse: one independent structural walk per file.

    In-process (``WORKER_KIND is None``); file texts come from
    ``parse_ctx.texts`` when the caller pre-read them, else from disk.
    """
    from tree_sitter import Language, Parser

    parser = Parser(Language(_LANGUAGE.value))
    texts = self.parse_ctx.texts if self.parse_ctx is not None else {}
    results = {}
    for rel in files:
      content = texts.get(rel)
      if content is None:
        full = os.path.join(self.package_root, rel)
        try:
          with open(full, encoding="utf-8") as handle:
            content = handle.read()
        except OSError as exc:
          raise ParseError(f"Could not read {rel}: {exc}") from exc
      results[rel] = self._parse_one(rel, content, parser)
    return results

  def _parse_one(self, file_path, content, parser):
    """Structural walk of one file: declarations, imports, package."""
    source = content.encode("utf-8")
    try:
      tree = parser.parse(source)
    except Exception as exc:
      raise ParseError(f"The tree-sitter parser failed on {file_path}: {exc}") from exc
    root = tree.root_node
    comments = self._comment_index(root, source)
    prefix = self.module_prefix(file_path)
    symbols = []
    imports = []
    import_aliases = {}
    for node in root.named_children:
      if node.type == "import_declaration":
        imports.extend(self._flatten_import(node, source))
        import_aliases.update(self._import_aliases(node, source))
        continue
      if node.type in _DECLARATION_TYPES:
        symbols.extend(
            self._extract_declaration(node, source, file_path, prefix, comments,
                                      import_aliases))
    header = self._collect_header(root, source)
    return ParseResult(
        symbols=symbols,
        module_imports=ModuleImports.build(imports={"go": imports}),
        module_header=header,
    )

  def _import_aliases(self, node, source):
    """Alias → import-path map for package-qualified call resolution.

    Go's package-qualified lookup binds the *local* name: the alias
    when written (``m "math/rand"`` → ``m``), the last path segment
    otherwise (``"math/rand"`` → ``rand``). Dot and blank imports
    bind no package-qualified name and are skipped.
    """
    aliases = {}
    stack = [node]
    while stack:
      spec = stack.pop()
      if spec.type in ("import_declaration", "import_spec_list"):
        stack.extend(spec.named_children)
        continue
      if spec.type != "import_spec":
        continue
      path = None
      alias = None
      for child in spec.named_children:
        if child.type in ("package_identifier", "dot", "blank"):
          alias = _node_text(child, source).strip()
        elif child.type == "interpreted_string_literal":
          for piece in child.named_children:
            if piece.type == "interpreted_string_literal_content":
              path = _node_text(piece, source).strip().strip('"').strip("`")
      if not path:
        continue
      if alias in (".", "_"):
        continue
      aliases[alias or path.rsplit("/", 1)[-1]] = path
    return aliases

  def _flatten_import(self, node, source):
    """All module paths of one ``import_declaration``.

    Both block (``import ( ... )``) and single-line forms flatten to
    the written path verbatim; aliasing (``m "math/rand"``, dot and
    blank imports) changes local binding only, so the raw spelling
    kept for the gate is the path, exactly as the session pass emits.
    """
    paths = []
    for spec in node.named_children:
      if spec.type == "import_spec_list":
        paths.extend(self._flatten_import(spec, source))
        continue
      if spec.type != "import_spec":
        continue
      for child in spec.named_children:
        if child.type == "interpreted_string_literal":
          for piece in child.named_children:
            if piece.type == "interpreted_string_literal_content":
              text = _node_text(piece, source).strip().strip('"').strip("`")
              if text:
                paths.append(text)
          break
    return paths

  def _extract_declaration(self, node, source, file_path, prefix, comments,
                           import_aliases):
    """One top-level declaration → symbol(s).

    Functions and methods yield ``function`` rows; ``type`` blocks
    yield one row per spec (struct/interface/alias/defined); const
    and var blocks yield one ``global`` row per spec name.
    """
    if node.type in ("function_declaration", "method_declaration"):
      return self._extract_function(node, source, file_path, prefix, comments,
                                    import_aliases)
    if node.type == "type_declaration":
      return self._extract_type(node, source, file_path, prefix)
    return self._extract_value_block(node, source, file_path, prefix)

  def _extract_function(self, node, source, file_path, prefix, comments,
                        import_aliases):
    """Function or method → one symbol; methods qualify via receiver."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
      return []
    name = _node_text(name_node, source).strip()
    receiver = node.child_by_field_name("receiver")
    if receiver is not None and node.type == "method_declaration":
      type_name = self._receiver_type_name(receiver, source)
      if type_name:
        name = f"{type_name}.{name}"
    qualified = f"{prefix}::{name}" if prefix else name
    docstring = preceding_block(comments, node.start_point[0])
    return [
        ExtractedSymbol(
            symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                     qualified_name=qualified),
            kind="function",
            qualified_name=qualified,
            signature=self._signature_of(node, name, source),
            relative_path=file_path,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            ast_hash=self.normalized_hash(node, source),
            docstring=docstring,
            leading_comments="",
            parent_symbol_id=None,
            calls=tuple(self._collect_calls(node, source, file_path, import_aliases)),
            dynamic_calls=(),
            keywords=(),
        )
    ]

  def _receiver_type_name(self, receiver, source):
    """The receiver's type identifier (``(t *T)`` → ``T``)."""
    stack = [receiver]
    while stack:
      node = stack.pop()
      if node.type in ("type_identifier", "generic_type"):
        if node.type == "generic_type":
          node = node.child_by_field_name("type") or node
        return _node_text(node, source).strip()
      stack.extend(node.named_children)
    return None

  def _extract_type(self, node, source, file_path, prefix):
    """``type ( ... )`` block or single spec → one symbol per spec."""
    symbols = []
    for spec in self._iter_specs(node):
      if spec.type not in ("type_spec", "type_spec_alias"):
        continue
      name_node = spec.child_by_field_name("name")
      if name_node is None:
        continue
      name = _node_text(name_node, source).strip()
      kind = self._type_kind(spec)
      qualified = f"{prefix}::{name}" if prefix else name
      symbols.append(
          ExtractedSymbol(
              symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                       qualified_name=qualified),
              kind=kind,
              qualified_name=qualified,
              signature=self._signature_of(spec, name, source),
              relative_path=file_path,
              start_line=spec.start_point[0] + 1,
              end_line=spec.end_point[0] + 1,
              ast_hash=self.normalized_hash(spec, source),
              docstring="",
              leading_comments="",
              parent_symbol_id=None,
              calls=(),
              dynamic_calls=(),
              keywords=(),
          ))
    return symbols

  def _iter_specs(self, node):
    """Spec nodes of a declaration, unwrapping grouped-list forms.

    ``type ( ... )`` / ``const ( ... )`` / ``var ( ... )`` wrap their
    specs in a ``*_spec_list`` child; single-spec declarations hold the
    spec directly.
    """
    for child in node.named_children:
      if child.type in ("type_spec_list", "const_spec_list", "var_spec_list"):
        yield from child.named_children
        continue
      yield child

  def _type_kind(self, spec):
    """Symbol kind for one type spec: struct/interface/else ``struct``."""
    del spec
    return "struct"

  def _extract_value_block(self, node, source, file_path, prefix):
    """``const``/``var`` block → one ``global`` symbol per spec name.

    Both single-spec declarations and grouped forms (``const ( ... )``
    wrapping a ``const_spec_list``) contribute; each spec's first
    identifier is the declared name (multi-name specs keep the first,
    the searchable surface).
    """
    symbols = []
    for spec in self._iter_specs(node):
      if spec.type not in ("const_spec", "var_spec"):
        continue
      for name_node in spec.named_children:
        if name_node.type != "identifier":
          continue
        name = _node_text(name_node, source).strip()
        qualified = f"{prefix}::{name}" if prefix else name
        symbols.append(
            ExtractedSymbol(
                symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                         qualified_name=qualified),
                kind="global",
                qualified_name=qualified,
                signature=self._signature_of(spec, name, source),
                relative_path=file_path,
                start_line=spec.start_point[0] + 1,
                end_line=spec.end_point[0] + 1,
                ast_hash=self.normalized_hash(spec, source),
                docstring="",
                leading_comments="",
                parent_symbol_id=None,
                calls=(),
                dynamic_calls=(),
                keywords=(),
            ))
        break
    return symbols

  def _signature_of(self, node, name, source):
    """Short declaration text (the declaration header, body excluded)."""
    text = _node_text(node, source).strip()
    head = text.split("{", 1)[0].strip()
    if not head:
      head = text
    if len(head) > 120:
      head = head[:117] + "..."
    return head or name

  def _collect_calls(self, node, source, file_path, import_aliases):
    """Statically-spelled callees inside one function body (CallEdges).

    A ``selector_expression`` callee whose qualifier is a *package
    alias* (``fmt.Println(..)``, ``util.Greeting(..)``) resolves to a
    fully-qualified ``<import-path>::<leaf>`` callee (kind
    ``namespace``) — Go's package-qualified lookup, phrased in the
    qualified-name syntax the graph's as-written rung matches.
    Aliasing (``m "math/rand"``) and dot/blank imports rebind the
    local name, so the alias→path map is built from the file's own
    import specs. An unresolvable qualifier (``s.Run()`` — s is a
    variable) stays as-written evidence: method calls through a
    variable receiver stay ``namespace`` with the written spelling —
    the graph resolves through the type lane, same policy as Rust's
   ``Type::method``. A bare ``identifier`` callee is a plain call
   resolved at parse time into the qualified-name syntax (Go's flat
   package scope puts every same-package name under the file's own
   import-path prefix — the graph's plain-call rung cannot guess a
   ``::`` prefix, since its module-scope candidate joins with a dot).
    """
    calls = []
    stack = [node]
    while stack:
      current = stack.pop()
      for child in current.named_children:
        if child.type == "call_expression":
          callee = child.child_by_field_name("function")
          if callee is not None:
            if callee.type == "selector_expression":
              qualifier_node = callee.child_by_field_name("operand")
              leaf_node = callee.child_by_field_name("field")
              qualifier = (_node_text(qualifier_node, source).strip()
                           if qualifier_node is not None else "")
              leaf = (_node_text(leaf_node, source).strip()
                      if leaf_node is not None else "")
              path = import_aliases.get(qualifier)
              if path and leaf:
                # Package-qualified call: mint the callee in the
                # qualified-name syntax (``demo-go/util::Greeting``)
                # the graph's as-written namespace rung matches.
                calls.append(
                    CallEdge(callee_name=f"{path}::{leaf}", call_kind="namespace"))
              else:
                # Variable receiver or unknown package: keep the
                # as-written spelling as evidence.
                calls.append(
                    CallEdge(callee_name=_node_text(callee, source).strip(),
                             call_kind="namespace"))
            elif callee.type == "identifier":
              bare = _node_text(callee, source).strip()
              prefix = self.module_prefix(file_path)
              # Same-package bare call: mint the callee in the
              # qualified-name syntax ({module/path}::{bare}) the
              # graph's as-written rung matches. Builtins (len, append)
              # and type conversions mint the bare name; they can never
              # match a local symbol and resolve as evidence.
              calls.append(
                  CallEdge(callee_name=(f"{prefix}::{bare}" if prefix else bare),
                           call_kind="plain"))
        if child.type not in ("function_declaration", "func_literal"):
          stack.append(child)
    return calls

  def _collect_header(self, root, source):
    """ModuleHeader with import lines (package docs surface via symbols)."""
    import_lines = []
    for node in root.named_children:
      if node.type == "import_declaration":
        import_lines.append(_node_text(node, source).strip())
    return ModuleHeader(
        import_lines=import_lines,
        bindings=[],
        constants=[],
    )

  def _comment_index(self, root, source):
    """All comments in one file, sorted by start line.

    Single-line comments carry ``(start, end, normalized_lines)`` with
    start == end — the ``preceding_block`` adjacency contract. Go doc
    comments are the same ``//`` form, so ``normalize_cpp_comment``
    strips them cleanly; block comments span their true line range.
    """
    comments = []
    stack = [root]
    while stack:
      node = stack.pop()
      if node.type == "comment":
        text = normalize_cpp_comment(_node_text(node, source))
        start = node.start_point[0]
        end = node.end_point[0]
        comments.append((start, end, text))
        continue
      stack.extend(node.named_children)
    comments.sort(key=lambda item: item[0])
    return comments
