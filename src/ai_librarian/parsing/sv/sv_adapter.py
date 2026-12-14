"""Language adapter for SystemVerilog sources.

Extracts modules, interfaces, packages, programs/checkers/classes,
and subroutines (``function``/``task`` declarations), records imports
(`` `include "x.svh" `` directives and ``import pkg::*`` /
``import pkg::item`` package imports), and classifies call sites:

* ``plain`` — bare name calls (``helper()``), package-scoped calls
  (``pkg::f()``) and hierarchical calls (``u_leaf.helper()``); the
  receiver text is kept verbatim and resolution is deferred. Module
  and interface *instantiations* ride the same edge kind with the
  instance name as receiver — structurally, an instantiation *is*
  the call site an agent needs ("where is module ``leaf`` used?").
* ``attribute`` — ``recv.method()`` where ``recv`` is a plain
  identifier: graph resolution may bind it to a class method.

Structural only (``REQUIRES_SESSION_PARSE`` stays False): like the
Python adapter, extraction is per-file over one tree-sitter tree, so
the parse stage never touches the libclang isolation transport for
SV packages. A semantic (elaborating) backend is future work behind
the adapter's ``SESSION_BACKEND`` seam.

Kind mapping (approved minimal extension of ``models.KINDS``):
``module``/``interface``/``package`` are first-class kinds;
``program``/``checker``/``config`` declarations map to ``class``;
``task`` maps to ``function`` at module/package scope and ``method``
inside an SV class (the only scope whose ``parent_symbol_id``
constraint the model admits).

Qualified names use ``::`` throughout, scoped by the enclosing
declaration (``pkg::func``, ``top::task1``, ``drv::run``); there is
no file-derived prefix, so ``module_prefix`` keeps its ``""``
default and the graph falls back to namespace-scope candidates.
"""

import os

from ai_librarian.models import (
    CallEdge,
    DynamicCall,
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
from ai_librarian.parsing.comments import normalize_cpp_comment, preceding_block

__all__ = ["SvAdapter"]

#: Declaration node type -> symbol kind. ``module``/``interface``/
#: ``package`` are first-class (Step 3a model extension);
#: ``program``/``checker``/``config`` reuse ``class`` per the
#: approved minimal mapping.
_DECL_KINDS = {
    "module_declaration": "module",
    "interface_declaration": "interface",
    "package_declaration": "package",
    "program_declaration": "class",
    "checker_declaration": "class",
    "class_declaration": "class",
    "config_declaration": "class",
}

_SUBROUTINE_NODES = ("function_declaration", "task_declaration",
                     "class_constructor_declaration")

#: Comment node types in the tree-sitter-systemverilog grammar (the
#: base walker only skips the type literally named ``comment``).
_COMMENT_NODES = frozenset(("one_line_comment", "block_comment"))


def _decl_name(node, source):
  """The declared name of a declaration node.

  Grammar shapes differ per construct: packages/classes expose a
  direct ``name`` field; modules/interfaces carry the name inside
  their ``*_ansi_header`` child; functions/tasks bury it inside
  ``*_body_declaration`` after the return-type node (``int f(...)``
  -> ``f``). Resolution order: ``name`` field at each of those two
  levels, then the first identifier in the header/body child, then
  the first identifier child overall. ``""`` when nothing matches.

  Class constructors are the exception: ``function new(...)`` has
  no identifier child at all (``new`` is a keyword token), and the
  language fixes the name, so it is returned directly.
  """
  if node.type == "class_constructor_declaration":
    return "new"
  named = node.child_by_field_name("name")
  if named is not None:
    return _node_text(named, source)
  for child in node.named_children:
    if child.type == "simple_identifier":
      return _node_text(child, source)
    if child.type.endswith(("_ansi_header", "_body_declaration")):
      inner = child.child_by_field_name("name")
      if inner is not None:
        return _node_text(inner, source)
      for sub in child.named_children:
        if sub.type == "simple_identifier":
          return _node_text(sub, source)
  return ""


def _signature(node, source):
  """One-line header text for a declaration (prompt display only)."""
  text = _node_text(node, source)
  header = text.split(";", 1)[0].strip()
  # Class bodies etc. span lines before any ';' in parameter lists is
  # possible; keep the display to the first line either way.
  return header.splitlines()[0].strip() if header else ""


@register_adapter
class SvAdapter(LanguageAdapter):
  """tree-sitter-systemverilog extractor; see module docstring.

  The adapter also implements this language's import grammar for
  every downstream stage (see ``base.LanguageAdapter`` for the hook
  contract):

  * ``import_roots`` — first ``::`` segment (``pkg::item`` -> ``pkg``;
    a bare include path contributes its whole spelling as candidate).
  * ``is_builtin_import`` — ``std`` / ``uvm_pkg`` roots are the
    language's own standard packages.
  * ``resolve_file_relative`` — `` `include `` paths resolve against
    the including file's directory first (the C++ quoted-include
    rule), restricted to the workspace.
  * ``local_module_names`` — directory-prefix chains of the file
    path (include anchors, mirroring the C++ adapter); declared-name
    locality for ``import pkg::*`` resolves through the indexed rung
    of the gate ladder once the package is indexed.
  * ``lane_key``/``search_query``/``search_api_query`` —
    SystemVerilog-flavored websearch lanes (the base defaults speak
    of a "python library" and must never leak into SV lanes).
  * ``interpretation`` — instantiation-shaped snippets for
    modules/interfaces, ``import pkg::*;`` for packages.
  """

  LANGUAGE_NAME = "sv"
  EXTENSIONS = (".sv", ".svh", ".v", ".vh")
  IMPORT_GROUPS = ("sv_include", "sv_import")
  MANIFEST_KINDS = ()
  BUILTIN_ROOTS = frozenset(("std", "uvm_pkg"))

  # -- import grammar -------------------------------------------------

  @staticmethod
  def is_builtin_import(raw_import, roots, system_dirs=None):
    """Whether one import names the language's own standard packages.

    ``std`` (IEEE std package) and ``uvm_pkg`` (UVM) have no package
    to resolve against; claiming them KNOWN-true here keeps them out
    of the external/websearch lanes. ``system_dirs`` is unused: SV
    has no toolchain include-path probe.
    """
    del system_dirs
    return any(root in SvAdapter.BUILTIN_ROOTS for root in roots)

  @staticmethod
  def import_roots(raw_import):
    """Import-root candidates for one raw SV import spelling.

    ``pkg::item`` / ``pkg::*`` spellings root at ``pkg``; include
    paths keep their whole spelling as the single candidate (the
    file-relative resolver, not the root ladder, settles them).

    Returns:
      tuple[str, ...]: Sanitized candidates, most specific first.
    """
    if "::" in raw_import:
      root = raw_import.split("::", 1)[0]
      return (root,) if root else ()
    return (raw_import,) if raw_import else ()

  @staticmethod
  def local_module_names(rel_path, package_root):
    """Directory-prefix chains one SV file contributes as anchors.

    `` `include `` resolution is path-based, so a file at
    ``rtl/pkg/defs.svh`` anchors the chain ``rtl/pkg/defs.svh`` plus
    its directory prefixes (mirroring the C++ adapter). Declared
    package/module names are *not* contributed here: this hook sees
    paths only, and name-based locality (``import pkg::*``) resolves
    through the gate's indexed rung once the package is indexed.
    """
    del package_root
    names = []
    parts = [p for p in rel_path.split("/") if p]
    for i in range(len(parts), 0, -1):
      names.append("/".join(parts[:i]))
    return tuple(names)

  @staticmethod
  def resolve_file_relative(raw_import, including_rel):
    """Resolve one `` `include `` spelling against its includer.

    Includes are quoted by grammar (`` `include "x.svh" ``), so the
    including file's directory is tried first (C++ quote rule); the
    raw string itself may also be workspace-relative. Containment is
    enforced against the includer's tree: a candidate escaping via
    ``..`` never resolves. On-disk existence is *not* consulted --
    the gate ladder owns existence (its local rung re-checks).

    Returns:
      str | None: Workspace-relative POSIX path, or ``None`` when the
      spelling is not path-like (a package import spelling).
    """
    if "::" in raw_import or not raw_import:
      return None
    candidates = []
    base_dir = os.path.dirname(including_rel)
    if base_dir:
      candidates.append(os.path.normpath(os.path.join(base_dir, raw_import)))
    candidates.append(os.path.normpath(raw_import))
    for candidate in candidates:
      posix = candidate.replace(os.sep, "/")
      if posix.startswith("../") or posix == ".." or posix.startswith("/"):
        continue
      return posix
    return None

  @staticmethod
  def lane_key(raw_import):
    """Lane key for one unresolvable SV import root.

    ``sv:``-prefixed like C++'s ``cpp:`` keys: ``lanes.lane_language``
    is the single decoder, and an unprefixed key would decode as
    Python. The root itself is the first ``::`` segment.
    """
    return "sv:" + raw_import.split("::", 1)[0]

  @staticmethod
  def search_query(root):
    """Web-search query describing one external SV dependency root."""
    return f"{root} SystemVerilog library package"

  @staticmethod
  def search_api_query(root, api):
    """Web-search query for one API of an external SV dependency."""
    return f"SystemVerilog {root} {api} reference documentation"

  @staticmethod
  def interpretation(record, package):
    """How an agent uses this symbol: instantiation or package import.

    Modules/interfaces are used by instantiation (``leaf u_leaf
    (...);``), packages by ``import pkg::*;`` + qualified calls;
    other kinds have no honest one-line form and return ``None``
    (the fetcher's unknown form). ``package`` (the payload dict) is
    unused beyond the contract.
    """
    del package
    kind = record.get("kind") or ""
    qualified = record.get("qualified_name") or ""
    leaf = qualified.split("::")[-1]
    if kind in ("module", "interface"):
      return {
          "kind": "instantiation",
          "snippet": f"{leaf} <instance> (...);",
          "symbol_ref": qualified,
          "origin": "declared",
      }
    if kind == "package":
      return {
          "kind": "import",
          "snippet": f"import {leaf}::*;",
          "symbol_ref": qualified,
          "origin": "declared",
      }
    return None

  # -- hashing ---------------------------------------------------------

  @staticmethod
  def normalized_serialization(node, source):
    """Base walk with SV comment node types also skipped.

    The systemverilog grammar names its comments
    ``one_line_comment``/``block_comment`` where the base walker
    skips only the type literally named ``comment``. Overriding here
    (rather than extending the base list) keeps every existing
    C++/Python symbol hash byte-identical.
    """
    # Faithful copy of the base walk (LanguageAdapter.
    # normalized_serialization) with the SV grammar's comment node
    # names added to the skip set; see the docstring above for why
    # the base implementation itself is untouched.
    lines = []
    stack = [node]
    while stack:
      current = stack.pop()
      if current.type == "comment" or current.type in _COMMENT_NODES:
        continue
      if current.is_named:
        lines.append(current.type)
      if current.named_child_count == 0:
        text = _node_text(current, source).strip()
        if text:
          lines.append(text)
      stack.extend(reversed(current.named_children))
    return "\n".join(lines)

  # -- extraction -------------------------------------------------------

  def extract_file(self, file_path, content, package_root=None):
    """Extract top-level declarations, subroutines, imports, calls.

    Purely structural: ``package_root`` is accepted for interface
    parity with the other adapters and ignored (file-relative
    include normalization is path-only; see
    :meth:`resolve_file_relative`).

    ``content`` arrives as decoded text from the parse stage (the
    Python adapter encodes it the same way); tree-sitter reports
    byte offsets, so the bytes form is canonical from here on.
    """
    del package_root
    if isinstance(content, str):
      content = content.encode("utf-8")
    # tree-sitter imports are deferred: the C-extension import costs
    # ~10ms and parsing/ is imported by tools that never parse.
    from tree_sitter import Language, Parser

    parser = Parser(Language(_LANGUAGE.value))
    tree = parser.parse(content)
    root = tree.root_node
    if not root.named_children and b"module" not in content[:4096]:
      raise ParseError(f"no SystemVerilog declarations in {file_path!r}")

    comments = self._comment_index(root, content)
    collector = _Collector(file_path, content, comments)
    collector.walk(root, scope="", parent_symbol_id=None, in_class=False)

    header = ModuleHeader(
        import_lines=tuple(collector.import_lines),
        bindings=tuple(collector.bindings),
        using_directives=(),
        constants=tuple(collector.constants),
    )
    return ParseResult(
        symbols=collector.symbols,
        module_imports=ModuleImports.build(
            imports={
                "sv_include": collector.includes,
                "sv_import": collector.package_imports,
            },
            bindings=tuple(collector.bindings),
        ),
        module_header=header,
        backend="tree_sitter",
    )

  @staticmethod
  def _comment_index(root, source):
    """``(start_line0, end_line0, normalized_lines)`` per comment node."""
    index = []
    stack = [root]
    while stack:
      node = stack.pop()
      if node.type in _COMMENT_NODES:
        text = _node_text(node, source)
        lines = normalize_cpp_comment(text)
        index.append((node.start_point.row, node.end_point.row, lines))
        continue  # comments have no named children to descend into
      stack.extend(reversed(node.named_children))
    index.sort()
    return index


class _Collector:
  """Single-pass walker accumulating symbols/imports for one file."""

  def __init__(self, file_path, source, comments):
    self.file_path = file_path
    self.source = source
    self.comments = comments
    self.symbols = []
    self.includes = []
    self.package_imports = []
    self.import_lines = []
    self.bindings = []
    self.constants = []

  # -- entry ------------------------------------------------------------

  def walk(self, node, scope, parent_symbol_id, in_class):
    """Walk ``node``'s children under ``scope`` (``""`` at file scope)."""
    for child in node.named_children:
      self._visit(child, scope, parent_symbol_id, in_class)

  def _visit(self, node, scope, parent_symbol_id, in_class):
    kind = _DECL_KINDS.get(node.type)
    if kind is not None:
      self._declaration(node, kind, scope, in_class)
    elif node.type in _SUBROUTINE_NODES:
      self._subroutine(node, scope, parent_symbol_id, in_class)
    elif node.type == "class_method":
      # SV class bodies wrap methods: <kind>_method -> declaration.
      for sub in node.named_children:
        if sub.type in _SUBROUTINE_NODES:
          self._subroutine(sub, scope, parent_symbol_id, in_class)
    elif node.type == "include_compiler_directive":
      self._include(node)
    elif node.type == "package_import_declaration":
      self._package_import(node)
    elif node.type == "module_instantiation":
      # Top-level instantiation (outside any declaration/subroutine):
      # no symbol owns the edge, so it is dropped here; declarations
      # and subroutines collect their own via _instantiations_in /
      # _calls_in when they walk their subtrees.
      pass
    elif node.type in _COMMENT_NODES or node.type == "ERROR":
      return
    else:
      # Anything else (statements, item lists, always blocks, ...):
      # descend so nested declarations (e.g. a class inside a
      # package body item list) and call sites are still found.
      self.walk(node, scope, parent_symbol_id, in_class)

  # -- declarations -------------------------------------------------------

  def _declaration(self, node, kind, scope, in_class):
    name = _decl_name(node, self.source)
    if not name:
      self.walk(node, scope, None, in_class)
      return
    qualified = f"{scope}::{name}" if scope else name
    symbol_id = f"|{qualified}"
    leading = preceding_block(self.comments, node.start_point.row)
    own_calls, own_dynamics = self._subtree_calls(node)
    self.symbols.append(
        ExtractedSymbol(
            symbol_id=symbol_id,
            kind=kind,
            qualified_name=qualified,
            signature=_signature(node, self.source),
            relative_path=self.file_path,
            start_line=node.start_point.row + 1,
            end_line=node.end_point.row + 1,
            ast_hash=SvAdapter.normalized_hash(node, self.source),
            docstring="",
            leading_comments=leading,
            parent_symbol_id=None,
            calls=own_calls,
            dynamic_calls=own_dynamics,
        ))
    is_class = node.type == "class_declaration"
    self.walk(node, qualified, symbol_id if is_class else None, is_class)

  def _subroutine(self, node, scope, parent_symbol_id, in_class):
    name = _decl_name(node, self.source)
    if not name:
      return
    qualified = f"{scope}::{name}" if scope else name
    kind = "method" if in_class else "function"
    calls, dynamics = self._calls_in(node)
    self.symbols.append(
        ExtractedSymbol(
            symbol_id=f"|{qualified}",
            kind=kind,
            qualified_name=qualified,
            signature=_signature(node, self.source),
            relative_path=self.file_path,
            start_line=node.start_point.row + 1,
            end_line=node.end_point.row + 1,
            ast_hash=SvAdapter.normalized_hash(node, self.source),
            docstring="",
            leading_comments=preceding_block(self.comments, node.start_point.row),
            parent_symbol_id=parent_symbol_id if in_class else None,
            calls=calls,
            dynamic_calls=dynamics,
            has_body=True,
        ))

  # -- imports -------------------------------------------------------------

  def _include(self, node):
    for child in node.named_children:
      if child.type == "quoted_string":
        spelling = _node_text(child, self.source).strip()
        if len(spelling) >= 2 and spelling[0] == '"' and spelling[-1] == '"':
          spelling = spelling[1:-1]
        if spelling and spelling not in self.includes:
          self.includes.append(spelling)
        self.import_lines.append(_node_text(node, self.source).strip())
        return

  def _package_import(self, node):
    for item in node.named_children:
      if item.type != "package_import_item":
        continue
      first = None
      for child in item.named_children:
        if child.type == "simple_identifier":
          first = _node_text(child, self.source)
          break
      if not first:
        continue
      text = _node_text(item, self.source).strip()
      raw = text if "::" in text else first
      if raw not in self.package_imports:
        self.package_imports.append(raw)
      self.import_lines.append(_node_text(node, self.source).strip())

  # -- calls ----------------------------------------------------------------

  def _subtree_calls(self, node):
    """Call edges in a declaration's subtree, minus nested owners.

    Instantiations and module-scope procedural calls (``initial`` /
    ``always`` blocks) belong to the enclosing declaration; calls
    inside nested declarations/subroutines belong to those symbols.
    Returns ``(calls, dynamic_calls)``.
    """
    edges = []
    dynamics = []
    stack = list(node.named_children)
    while stack:
      current = stack.pop()
      if current.type in _DECL_KINDS or current.type in _SUBROUTINE_NODES:
        continue  # nested owners collect their own calls
      if current.type == "module_instantiation":
        edge = self._instantiation_edge(current)
        if edge is not None:
          edges.append(edge)
        continue
      if current.type == "subroutine_call":
        self._append_classified(current, edges, dynamics)
        continue
      stack.extend(reversed(current.named_children))
    return tuple(edges), tuple(dynamics)

  def _append_classified(self, node, edges, dynamics):
    classified = self._classify_call(node)
    if classified is None:
      return
    kind, edge = classified
    if kind == "dynamic":
      dynamics.append(edge)
    else:
      edges.append(edge)

  def _instantiation_edge(self, node):
    type_node = node.child_by_field_name("instance_type")
    if type_node is None:
      for child in node.named_children:
        if child.type in ("simple_identifier", "scoped_name",
                          "hierarchical_identifier"):
          type_node = child
          break
    if type_node is None:
      return None
    callee = _node_text(type_node, self.source).strip()
    instance = ""
    for child in node.named_children:
      if child.type != "hierarchical_instance":
        continue
      # `u_leaf(.clk(clk))` -> hierarchical_instance -> name_of_instance
      # -> simple_identifier (`u_leaf`).
      for sub in child.named_children:
        holder = sub
        if sub.type == "name_of_instance":
          for inner in sub.named_children:
            if inner.type == "simple_identifier":
              holder = inner
              break
        if holder.type == "simple_identifier":
          instance = _node_text(holder, self.source).strip()
          break
      break
    return CallEdge(
        receiver=instance,
        callee_name=callee,
        call_kind="plain",
    )

  def _calls_in(self, node):
    """Subroutine-call edges + dynamics inside one subroutine body."""
    edges = []
    dynamics = []
    stack = list(node.named_children)
    while stack:
      current = stack.pop()
      if current.type == "subroutine_call":
        self._append_classified(current, edges, dynamics)
        continue
      if current.type == "module_instantiation":
        edge = self._instantiation_edge(current)
        if edge is not None:
          edges.append(edge)
        continue
      stack.extend(reversed(current.named_children))
    return tuple(edges), tuple(dynamics)

  def _classify_call(self, node):
    """One ``subroutine_call`` -> (kind, edge) or None.

    ``a.b.c()`` (deep hierarchy) is a DynamicCall: no static model
    binds it. ``pkg::f()`` and ``x.f()`` are spelling edges (the
    graph's ``plain`` handler understands dotted/``::`` receivers);
    bare ``f()`` is plain with an empty receiver. System tasks
    (``$display``) are dropped: they have no symbol surface.
    """
    # The call target is the node's text up to the argument list:
    # grammar shapes vary (``tf_call`` carries segment children,
    # ``method_call`` carries a scoped primary), but the spelling
    # before the first ``(`` is uniformly the target.
    text = _node_text(node, self.source).split("(", 1)[0].strip()
    if not text or text.startswith("$"):
      return None
    segments = text.replace("::", ".").split(".")
    segments = [s for s in segments if s]
    if not segments:
      return None
    if len(segments) > 2:
      return "dynamic", DynamicCall(
          receiver_expr=".".join(segments[:-1]),
          method_name=segments[-1],
      )
    if len(segments) == 2:
      receiver, callee = segments
      return "attribute", CallEdge(
          receiver=receiver,
          callee_name=callee,
          call_kind="attribute",
      )
    return "plain", CallEdge(
        receiver="",
        callee_name=segments[0],
        call_kind="plain",
    )


class _Language:
  """Lazy tree-sitter Language loader; keeps import cost off module load."""

  def __init__(self):
    self._loaded = None

  @property
  def value(self):
    if self._loaded is None:
      import tree_sitter_systemverilog

      self._loaded = tree_sitter_systemverilog.language()
    return self._loaded


_LANGUAGE = _Language()
