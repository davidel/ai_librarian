"""Structural tree-sitter walking for C++ sources.

The symbol half of the CppAdapter: the structural (tree-sitter) parse
behind the cascade, the depth-first walk emitting ExtractedSymbols
(free functions, classes/structs, member functions, primary
templates), and call-edge collection/classification. Attribute-
resolution and header/constant scanning live in cpp_scan; the lazy
tree-sitter Language loader lives here because only the walk parses.
"""

from ai_librarian.models import CallEdge, ExtractedSymbol
from ai_librarian.parsing.base import (
    ModuleHeader,
    ParseError,
    ParseResult,
    _node_text,
)
from ai_librarian.parsing.comments import normalize_cpp_comment, preceding_block


class _CppWalkMixin:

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
    comments = self._comment_index(root, source_bytes)
    symbols = []
    self._walk(root, source_bytes, file_path, "", symbols, comments)
    header = self._collect_header(root, source_bytes, file_path, comments)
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

  def _walk(self, node, source, file_path, namespace, out, comments):
    """Depth-first walk emitting ExtractedSymbols into ``out``.

    Args:
      node: tree-sitter node to walk (usually translation_unit or a
        namespace/extern body).
      source: Raw source bytes the node indexes into.
      file_path: Package-root-relative path of the file.
      namespace: Qualified namespace prefix accumulated so far
        ("" for file scope, "geometry" inside ``namespace geometry``).
      out: List to append ExtractedSymbols to.
      comments: Per-file comment index from :func:`_comment_index`.
    """
    for child in node.named_children:
      if child.type == "namespace_definition":
        # Anonymous namespaces (``namespace { ... }``) have no name
        # field; they contribute no namespace prefix. Named ones read
        # the identifier and push it onto the qualified prefix.
        name_node = child.child_by_field_name("name")
        if name_node is None:
          self._walk(child.child_by_field_name("body"), source, file_path, namespace,
                     out, comments)
          continue
        name = _node_text(name_node, source)
        self._walk(child.child_by_field_name("body"), source, file_path,
                   f"{namespace}{name}::", out, comments)
      elif child.type == "function_definition":
        symbol = self._function_symbol(child, source, file_path, namespace, comments)
        if symbol is not None:
          out.append(symbol)
      elif child.type == "declaration":
        # Free-function prototype (header declaration): emitted as a
        # body-less function symbol so `merge_header_and_impl` can pair
        # it with the out-of-line definition (decl span + leading
        # comments). Non-function declarations return None inside
        # `_function_symbol` and are ignored here.
        symbol = self._function_symbol(child, source, file_path, namespace, comments)
        if symbol is not None:
          out.append(symbol)
      elif child.type == "template_declaration":
        # Primary template only: specializations are separate
        # declarations with the same name and would explode the symbol
        # count for no discovery value. The comment anchor is the
        # template wrapper itself — documentation sits above
        # ``template <...>``, not above the inner definition.
        for inner in child.named_children:
          if inner.type == "function_definition":
            symbol = self._function_symbol(inner,
                                           source,
                                           file_path,
                                           namespace,
                                           comments,
                                           anchor=child)
            if symbol is not None:
              out.append(symbol)
          elif inner.type == "declaration":
            symbol = self._function_symbol(inner,
                                           source,
                                           file_path,
                                           namespace,
                                           comments,
                                           anchor=child)
            if symbol is not None:
              out.append(symbol)
          elif inner.type in ("class_specifier", "struct_specifier"):
            # Template classes/structs: the primary template is a real
            # discovery target (fmt/nlohmann style headers are mostly
            # template classes). Specializations share the name and are
            # disambiguated downstream like overloads.
            self._class_symbol(inner,
                               source,
                               file_path,
                               namespace,
                               out,
                               comments,
                               anchor=child)
      elif child.type in ("class_specifier", "struct_specifier"):
        self._class_symbol(child, source, file_path, namespace, out, comments)
      elif child.type in ("preproc_ifdef", "preproc_if", "preproc_else",
                          "preproc_elif"):
        # Include guards and conditional blocks wrap the real body of
        # virtually every real-world header; descend without changing
        # the namespace context (condition identifiers inside hit no
        # branch and are ignored).
        self._walk(child, source, file_path, namespace, out, comments)
      # Pure field/variable declarations are recorded by _class_symbol
      # (members) or the header scan (namespace-scope constants);
      # nothing more to do at this level.
      # (no else: other node kinds are not discovery targets)

  def _qualified_name(self, namespace, name):
    return f"{namespace}{name}" if namespace else name

  def _function_symbol(self, node, source, file_path, namespace, comments, anchor=None):
    """Build one ExtractedSymbol for a function node.

    Handles both ``function_definition`` nodes (definitions, which
    collect call edges) and namespace-scope ``declaration`` nodes
    (prototypes: body-less symbols that `merge_header_and_impl` pairs
    with out-of-line definitions). ``anchor`` is the outermost node the
    definition sits under (template wrapper) — the leading-comment
    block is searched above it; defaults to ``node`` itself.
    """
    is_definition = node.type == "function_definition"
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
        leading_comments=preceding_block(comments, (anchor or node).start_point[0]),
        # Dangling parent ids are tolerated: Phase 3 resolves them
        # against the package symbol table (the class may live in the
        # header file, not this one).
        parent_symbol_id=parent_id,
        calls=tuple(self._collect_calls(node, source)) if is_definition else (),
        keywords=self._keywords(declarator, source),
        has_body=is_definition,
    )

  def _class_symbol(self,
                    node,
                    source,
                    file_path,
                    namespace,
                    out,
                    comments,
                    anchor=None):
    """Build the class/struct ExtractedSymbol plus its in-class methods.

    ``anchor`` is the outermost node (template wrapper) the class sits
    under; the class's leading-comment block is searched above it.
    """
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
        leading_comments=preceding_block(comments, (anchor or node).start_point[0]),
        keywords=(),
    )
    out.append(class_symbol)
    body = node.child_by_field_name("body")
    if body is None:
      return
    self._class_members(body, source, file_path, namespace, out, comments, name,
                        class_symbol)

  def _class_members(self, body, source, file_path, namespace, out, comments, name,
                     class_symbol):
    """Append in-class member symbols (methods and declarations)."""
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
        # enclosing namespace, so they get the real prefix. The anchor
        # is the outer child: a friend's documentation sits above
        # ``friend``, not above the nested definition.
        method = self._function_symbol(fn,
                                       source,
                                       file_path,
                                       namespace if is_friend else "",
                                       comments,
                                       anchor=child)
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
                    leading_comments=preceding_block(comments, child.start_point[0]),
                    parent_symbol_id=class_symbol.symbol_id,
                    keywords=self._keywords(declarator, source),
                    # Body-less by construction: this is a declaration.
                    has_body=False,
                ))

  def _comment_index(self, root, source):
    """Every comment node in the file as (start, end, lines), 0-based.

    Built once per file by a recursive walk; ``preceding_block`` then
    answers per-symbol queries by line adjacency. Comments inside a
    definition are indexed too — they simply never end immediately
    above another definition's start, so they attach to nothing.
    """
    comments = []
    stack = [root]
    while stack:
      node = stack.pop()
      if node.type == "comment":
        comments.append((
            node.start_point[0],
            node.end_point[0],
            normalize_cpp_comment(_node_text(node, source)),
        ))
        continue
      stack.extend(node.named_children)
    comments.sort(key=lambda item: item[0])
    return comments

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
