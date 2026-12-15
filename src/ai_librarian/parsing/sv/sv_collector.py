"""SystemVerilog single-file collector: the tree-sitter walk.

Split from `sv_adapter` along the class boundary the code already
drew: the adapter owns the import grammar (roots, builtins,
filelists, declared scope); this module owns the per-file walk --
declaration-name/signature helpers and the `_Collector` walker that
accumulates symbols, imports, bindings, and call edges for one file.
Direction is one-way (adapter -> collector -> base/comments/models);
the adapter class is handed to `_Collector` so `normalized_hash`
dispatches through the SV serialization override.
"""

from ai_librarian.models import (
    CallEdge,
    DynamicCall,
    ExtractedSymbol,
)
from ai_librarian.parsing.base import _node_text
from ai_librarian.parsing.comments import preceding_block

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

#: Body-less subroutine declarations: ``extern`` prototypes inside a
#: class body and DPI import prototypes. They declare a callable
#: name/signature without a body (``has_body=False``); a matching
#: out-of-class definition (or the C implementation, for DPI) carries
#: the body. The collector dedups prototype/body pairs by preferring
#: the symbol that has a body.
_PROTOTYPE_NODES = ("class_constructor_prototype", "function_prototype",
                    "task_prototype", "dpi_function_proto", "dpi_task_proto")

#: Terminator token that closes each subroutine declaration kind.
#: A MISSING terminator means the grammar manufactured this node
#: during error recovery (e.g. a ``typedef function ...`` callback
#: type, which grammar 0.5.0 misparses as an unterminated
#: ``function_declaration``) — such nodes are not declarations.
_SUBROUTINE_TERMINATORS = {
    "function_declaration": "endfunction",
    "task_declaration": "endtask",
    "class_constructor_declaration": "endfunction",
}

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
    if child.type.endswith(("_ansi_header", "_nonansi_header", "_body_declaration")):
      inner = child.child_by_field_name("name")
      if inner is not None:
        return _node_text(inner, source)
      for sub in child.named_children:
        if sub.type == "simple_identifier":
          return _node_text(sub, source)
  return ""


def _prototype_name(node, source):
  """Declared name of a body-less prototype node.

  ``function_prototype``/``task_prototype``/``dpi_*_proto`` carry the
  name as a direct ``simple_identifier`` child (after an optional
  return-type node); ``class_constructor_prototype`` has no
  identifier child at all (``new`` is a keyword token) and the
  language fixes the name.
  """
  if node.type == "class_constructor_prototype":
    return "new"
  for child in node.named_children:
    if child.type == "simple_identifier":
      return _node_text(child, source)
    if child.type in ("function_prototype", "task_prototype"):
      # ``dpi_function_proto`` wraps a plain ``function_prototype``.
      inner = _prototype_name(child, source)
      if inner:
        return inner
  return ""


def _class_scope_name(node, source):
  """Class name from an out-of-class definition's ``class_scope``.

  ``function drv::new(...)`` / ``task drv::run()`` carry a
  ``class_scope`` child (``drv::``) either directly on the
  declaration (constructors) or inside its ``*_body_declaration``
  (functions/tasks). Returns the class name, or ``""`` when the
  declaration is not class-scoped.
  """
  holders = [node]
  holders.extend(child for child in node.named_children
                 if child.type.endswith("_body_declaration"))
  for holder in holders:
    for child in holder.named_children:
      if child.type != "class_scope":
        continue
      for sub in child.named_children:
        if sub.type == "class_type":
          for inner in sub.named_children:
            if inner.type == "simple_identifier":
              return _node_text(inner, source)
  return ""


def _signature(node, source):
  """One-line header text for a declaration (prompt display only).

  The header runs to the first ``;`` (the ANSI port list / parameter
  overrides live before it, so ``module alu (input logic clk, ...)``
  keeps its ports); newlines collapse to single spaces, matching the
  Python/C++ structural adapters' whitespace-joined, 120-char-capped
  convention.
  """
  text = _node_text(node, source)
  header = " ".join(text.split(";", 1)[0].split())
  if len(header) > 120:
    return header[:117] + "..."
  return header


class _Collector:
  """Single-pass walker accumulating symbols/imports for one file."""

  def __init__(self, file_path, source, comments, adapter_cls):
    self.file_path = file_path
    self.source = source
    self.comments = comments
    self._adapter_cls = adapter_cls
    self.symbols = []
    self.includes = []
    self.guarded_includes = []
    self._guard_depth = 0
    self.package_imports = []
    self.import_lines = []
    self.bindings = []
    self.constants = []

  def walk(self, node, scope, parent_symbol_id, in_class):
    """Walk ``node``'s children under ``scope`` (``""`` at file scope)."""
    for child in node.named_children:
      self._visit(child, scope, parent_symbol_id, in_class)

  def _visit(self, node, scope, parent_symbol_id, in_class):
    # Guard annotation: `ifndef/`ifdef opens a guarded region,
    # `elsif/`else keeps the current depth, `endif` closes it. The
    # annotation records *that* an include sat under a guard; no
    # semantics (which macro, which branch) are evaluated.
    if node.type == "conditional_compilation_directive":
      text = _node_text(node, self.source).strip()
      head = text.split(None, 1)[0] if text else ""
      if head in ("`ifdef", "`ifndef"):
        self._guard_depth += 1
      elif head == "`endif" and self._guard_depth > 0:
        self._guard_depth -= 1
    kind = _DECL_KINDS.get(node.type)
    if kind is not None:
      self._declaration(node, kind, scope, in_class)
    elif node.type in _SUBROUTINE_NODES:
      if not self._is_phantom_subroutine(node):
        self._subroutine(node, scope, parent_symbol_id, in_class)
    elif node.type == "class_method":
      # SV class bodies wrap methods: <kind>_method -> declaration
      # (with a body) or prototype (``extern`` declaration without).
      for sub in node.named_children:
        if sub.type in _SUBROUTINE_NODES:
          if not self._is_phantom_subroutine(sub):
            self._subroutine(sub, scope, parent_symbol_id, in_class)
        elif sub.type in _PROTOTYPE_NODES:
          self._prototype(sub, scope, parent_symbol_id, in_class)
    elif node.type == "dpi_import_export":
      self._dpi(node, scope, parent_symbol_id, in_class)
    elif node.type in _PROTOTYPE_NODES:
      self._prototype(node, scope, parent_symbol_id, in_class)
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
            ast_hash=self._adapter_cls.normalized_hash(node, self.source),
            docstring="",
            leading_comments=leading,
            parent_symbol_id=None,
            calls=own_calls,
            dynamic_calls=own_dynamics,
        ))
    is_class = node.type == "class_declaration"
    self.walk(node, qualified, symbol_id if is_class else None, is_class)

  @staticmethod
  def _is_phantom_subroutine(node):
    """Whether ``node`` is a grammar error-recovery artifact.

    Grammar 0.5.0 misparses ``typedef function ... cb_t(int);`` as an
    ERROR token plus an unterminated ``function_declaration`` whose
    ``endfunction`` child is MISSING. A genuine declaration (and any
    truncated-at-EOF one the collector should also skip) ends with a
    real terminator token.
    """
    terminator = _SUBROUTINE_TERMINATORS.get(node.type)
    if terminator is None:
      return False
    # The terminator sits on the declaration for constructors but
    # inside ``*_body_declaration`` for functions/tasks.
    candidates = list(node.children)
    for child in node.named_children:
      if child.type.endswith("_body_declaration"):
        candidates.extend(child.children)
    for child in candidates:
      if child.type == terminator:
        return child.is_missing
    return False

  def _append_symbol(self, symbol):
    """Append ``symbol``, preferring a body over a body-less twin.

    An ``extern`` prototype (``has_body=False``) and its out-of-class
    definition share one ``symbol_id``; the store upserts
    last-write-wins, so a prototype listed after its body (or in
    another file processed later) must not clobber the body. The
    collector keeps the first body-bearing symbol per id and drops
    later body-less duplicates; body-less symbols are kept only when
    no body has been seen (DPI imports, lone prototypes).
    """
    for index, existing in enumerate(self.symbols):
      if existing.symbol_id != symbol.symbol_id:
        continue
      if existing.has_body or not symbol.has_body:
        return
      self.symbols[index] = symbol
      return
    self.symbols.append(symbol)

  def _subroutine(self, node, scope, parent_symbol_id, in_class):
    name = _decl_name(node, self.source)
    if not name:
      return
    class_name = "" if in_class else _class_scope_name(node, self.source)
    if class_name:
      # Out-of-class definition (``function drv::new(...)``): the
      # class scope replaces the syntactic scope. ``method``
      # requires a parent id; ``|<class>`` resolves when the class
      # is in the same package and dangles harmlessly otherwise.
      qualified = f"{class_name}::{name}"
      kind = "method"
      parent_id = f"|{class_name}"
    else:
      qualified = f"{scope}::{name}" if scope else name
      kind = "method" if in_class else "function"
      parent_id = parent_symbol_id if in_class else None
    calls, dynamics = self._calls_in(node)
    edges = list(calls)
    edges.extend(self._bare_calls(node))
    self._append_symbol(
        ExtractedSymbol(
            symbol_id=f"|{qualified}",
            kind=kind,
            qualified_name=qualified,
            signature=_signature(node, self.source),
            relative_path=self.file_path,
            start_line=node.start_point.row + 1,
            end_line=node.end_point.row + 1,
            ast_hash=self._adapter_cls.normalized_hash(node, self.source),
            docstring="",
            leading_comments=preceding_block(self.comments, node.start_point.row),
            parent_symbol_id=parent_id,
            calls=tuple(edges),
            dynamic_calls=dynamics,
            has_body=True,
        ))

  def _prototype(self, node, scope, parent_symbol_id, in_class):
    """Record a body-less declaration (``extern``/DPI prototype)."""
    name = _prototype_name(node, self.source)
    if not name:
      return
    qualified = f"{scope}::{name}" if scope else name
    kind = "method" if in_class else "function"
    self._append_symbol(
        ExtractedSymbol(
            symbol_id=f"|{qualified}",
            kind=kind,
            qualified_name=qualified,
            signature=_signature(node, self.source),
            relative_path=self.file_path,
            start_line=node.start_point.row + 1,
            end_line=node.end_point.row + 1,
            ast_hash=self._adapter_cls.normalized_hash(node, self.source),
            docstring="",
            leading_comments=preceding_block(self.comments, node.start_point.row),
            parent_symbol_id=parent_symbol_id if in_class else None,
            calls=(),
            dynamic_calls=(),
            has_body=False,
        ))

  def _dpi(self, node, scope, parent_symbol_id, in_class):
    """Handle ``import "DPI-C" ...``; ignore ``export`` directives.

    An import declares a callable implemented in C: recording it as
    a body-less symbol lets call sites resolve to a real declaration.
    An export merely marks an SV-defined subroutine for C callers;
    the definition itself is collected as a normal declaration, so
    exports create no symbol (and no phantom body-less twin).
    """
    is_import = any(child.type == "import" for child in node.children)
    if not is_import:
      return
    for child in node.named_children:
      if child.type in _PROTOTYPE_NODES:
        self._prototype(child, scope, parent_symbol_id, in_class)

  def _include(self, node):
    for child in node.named_children:
      if child.type == "quoted_string":
        spelling = _node_text(child, self.source).strip()
        if len(spelling) >= 2 and spelling[0] == '"' and spelling[-1] == '"':
          spelling = spelling[1:-1]
        if spelling and spelling not in self.includes:
          self.includes.append(spelling)
        if spelling and self._guard_depth > 0 and \
            spelling not in self.guarded_includes:
          self.guarded_includes.append(spelling)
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
        edges.extend(self._instantiation_edges(current))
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

  def _instantiation_edges(self, node):
    """One edge per ``hierarchical_instance`` in the instantiation.

    ``leaf u_a (...), u_b (...);`` declares several instances of one
    type in a single statement; the grammar carries one
    ``hierarchical_instance`` child per instance, so emit an edge
    (receiver = instance name) for each. An instantiation with no
    instance children (anonymous) yields a single receiver-less
    edge, preserving the previous spelling-level signal.
    """
    type_node = node.child_by_field_name("instance_type")
    if type_node is None:
      for child in node.named_children:
        if child.type in ("simple_identifier", "scoped_name",
                          "hierarchical_identifier"):
          type_node = child
          break
    if type_node is None:
      return ()
    callee = _node_text(type_node, self.source).strip()
    if not callee:
      return ()
    edges = []
    for child in node.named_children:
      if child.type != "hierarchical_instance":
        continue
      instance = ""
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
      edges.append(CallEdge(
          receiver=instance,
          callee_name=callee,
          call_kind="plain",
      ))
    if not edges:
      edges.append(CallEdge(
          receiver="",
          callee_name=callee,
          call_kind="plain",
      ))
    return tuple(edges)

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
        edges.extend(self._instantiation_edges(current))
        continue
      stack.extend(reversed(current.named_children))
    return tuple(edges), tuple(dynamics)

  def _bare_calls(self, node):
    """``super.new(...)``/``this.m(...)`` edges the grammar leaves bare.

    Inside a class constructor the grammar emits ``super . new (``
    as bare tokens directly under the declaration instead of a
    ``subroutine_call`` subtree, so the tree walk never sees a call
    node. Scan the declaration's direct children (named and unnamed)
    for ``super``/``this`` ``.`` identifier ``(`` and emit the same
    attribute edge the ``tf_call`` shape produces in-class.
    """
    edges = []
    children = node.children
    for index, child in enumerate(children):
      if child.type not in ("super", "this"):
        continue
      lookahead = children[index + 1:index + 4]
      if len(lookahead) < 3:
        continue
      dot, name, paren = lookahead
      if dot.type != "." or paren.type != "(":
        continue
      if name.type == "new" or name.is_named:
        callee = _node_text(name, self.source).strip()
        if callee:
          edges.append(
              CallEdge(
                  receiver=child.type,
                  callee_name=callee,
                  call_kind="attribute",
              ))
    return edges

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
