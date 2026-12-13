"""Namespace-scope context and constant scanning for C++ sources.

The header half of the CppAdapter: collects module-scope context
(includes with bracket spellings, using-directives) and namespace-scope
C++ constants — const/constexpr variable bindings and enum
declarations (each enumerator becomes a constant) — as
``_CppHeaderData``, which the adapter core wraps into the ModuleHeader.
Pure tree-sitter reasoning over one file's text; no parse cascade and
no structural walking here (see cpp_walk).
"""

from ai_librarian.models import ExtractedSymbol, ModuleImports
from ai_librarian.parsing.base import _node_text
from ai_librarian.parsing.comments import preceding_block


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


class _CppScanMixin:

  def _collect_header(self, module_node, source, file_path, comments, namespace=""):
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
        symbol, pair = self._extract_define(node, source, file_path, comments)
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
          nested = self._collect_header(body,
                                        source,
                                        file_path,
                                        comments,
                                        namespace=nested_ns)
          constant_symbols.extend(nested.symbols)
          constant_pairs.extend(nested.constants)
      elif node.type in ("declaration", "type_definition"):
        # "type_definition" is how tree-sitter-cpp spells `enum class`.
        for symbol, pair in self._declaration_constants(node,
                                                        source,
                                                        file_path,
                                                        comments,
                                                        namespace=namespace):
          constant_symbols.append(symbol)
          constant_pairs.append(pair)
      elif node.type == "enum_specifier":
        # Bare `enum X {...}` at namespace scope, not inside a
        # declaration.
        enum_symbols, enum_pairs = self._enum_constants(node,
                                                        source,
                                                        file_path,
                                                        comments,
                                                        namespace=namespace)
        constant_symbols.extend(enum_symbols)
        constant_pairs.extend(enum_pairs)
    return _CppHeaderData(
        import_lines=import_lines,
        using_directives=using_directives,
        constants=constant_pairs,
        symbols=constant_symbols,
    )

  def _declaration_constants(self, node, source, file_path, comments, namespace=""):
    """Constant symbols from one namespace-scope declaration.

    Handles const/constexpr variable bindings (requires an init
    declarator), enum declarations (each enumerator becomes a
    constant), and skips function prototypes / plain extern
    declarations (no value binding).
    """
    enum_node = next((c for c in node.named_children if c.type == "enum_specifier"),
                     None)
    if enum_node is not None:
      return self._enum_constants(enum_node,
                                  source,
                                  file_path,
                                  comments,
                                  namespace=namespace)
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
        leading_comments=preceding_block(comments, node.start_point[0]),
        # The binding is the content; has_body=False is for
        # declaration-only functions/methods.
        has_body=True,
    )
    preview = " ".join(_node_text(init_node, source).split())
    if len(preview) > 80:
      preview = preview[:77] + "..."
    return [(symbol, (name, preview))]

  def _enum_constants(self, node, source, file_path, comments, namespace=""):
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
              leading_comments=preceding_block(comments, child.start_point[0]),
              has_body=True,
          ))
      pairs.append((name, value_text))
    return constants, pairs

  def _extract_define(self, node, source, file_path, comments):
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
        leading_comments=preceding_block(comments, node.start_point[0]),
        has_body=True,
    )
    preview = " ".join(_node_text(value_node, source).split())
    if len(preview) > 80:
      preview = preview[:77] + "..."
    return symbol, (name, preview)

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
