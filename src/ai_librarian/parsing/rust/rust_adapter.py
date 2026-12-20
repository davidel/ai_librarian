"""Language adapter for Rust sources (``.rs``).

Extracts crate-root and module-file symbols — functions, structs,
enums, unions, traits, type aliases, consts, statics, macros, and
modules (inline ``mod m { .. }`` plus ``mod m;`` declarations) — plus
impl methods (``Type::method``; trait impls qualified as
``Type::method`` with the trait recorded in the signature, since the
crate-local name call sites use is the type's). Use declarations are
flattened leaf-by-leap into import roots (design D3, `use_tree.py`).

Import grammar for the gate (design D4's ladder, expressed through
the adapter contract):

* ``import_roots`` — one flattened root per use leaf, verbatim
  ``::``-joined spelling (``crate::util::colors``, ``serde::Serialize``,
  ``a::b::e``). Roots are language-level paths, not package roots: the
  lane-classification hooks below decide INTERNAL vs EXTERNAL.
* ``BUILTIN_ROOTS`` — Rust core/std crates with a std prelude
  presence; a bare ``use std::io`` root classifies KNOWN through this
  table exactly like Node builtins do.
* ``normalize_root`` — verbatim; Rust crate names are case-sensitive
  and ``-``/``_`` are distinct.

Lane (design D1): one lane per crate keyed ``rust:<crate name>``
from Cargo.toml. Crate-internal paths (``crate::``-prefixed or
resolved lane-local) stay inside the lane; bare paths whose first
segment names a Cargo dependency (or a std/core crate) classify
KNOWN; anything else is UNLISTED and reaches the websearch lane.
``super::``/``self::`` roots carry their written form; file-relative
resolution (``resolve_file_relative`` → ``mod_file_candidates``)
binds ``mod m;`` declarations to ``m.rs`` / ``m/mod.rs`` so the gate's
local ladder links module declarations to their files.

Design notes (slice 3, see .chatty/scratch/rust_slice3_plan.md):
single crate per package (D2) — workspace members are separate
discovered packages; no derive-macro invented symbols (D6); ``pub
use`` re-exports are import roots + edges, never duplicate symbol
rows (D5).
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
from ai_librarian.parsing.rust import modtree, use_tree
from ai_librarian.parsing.rust.cargo import cargo_dependency_names, cargo_package_name

__all__ = ["RustAdapter", "RUST_BUILTIN_ROOTS"]

#: Crates shipped with the Rust toolchain and available without a
#: Cargo.toml entry (std re-exports core/alstdc internals under these
#: names). The canonical set for the current stable line; curated like
#: every other ecosystem allowlist.
RUST_BUILTIN_ROOTS = frozenset((
    "alloc",
    "core",
    "proc_macro",
    "std",
    "test",
))

#: Top-level item nodes extracted as symbols (name field required).
_ITEM_TYPES = (
    "const_item",
    "enum_item",
    "function_item",
    "function_signature_item",
    "macro_definition",
    "static_item",
    "struct_item",
    "trait_item",
    "type_item",
    "union_item",
)

#: Node kinds mapped to the index's symbol ``kind`` vocabulary.
_KIND_BY_NODE = {
    "const_item": "global",
    "enum_item": "global",
    "function_item": "function",
    "function_signature_item": "function",
    # Macros are callable surface; the model's kind vocabulary has no
    # separate macro slot, and call sites invoke them like functions.
    "macro_definition": "function",
    "static_item": "global",
    "struct_item": "struct",
    "trait_item": "interface",
    "type_item": "global",
    "union_item": "struct",
}


class _Grammar:
  """Lazy tree-sitter Language loader; keeps import cost off module load."""

  def __init__(self):
    self._loaded = None

  @property
  def value(self):
    if self._loaded is None:
      import tree_sitter_rust

      self._loaded = tree_sitter_rust.language()
    return self._loaded


_LANGUAGE = _Grammar()


class RustAdapter(LanguageAdapter):
  """tree-sitter-rust extractor; see module docstring for semantics."""

  LANGUAGE_NAME = "rust"
  EXTENSIONS = (".rs",)
  #: ModuleImports group key for this language's raw use spellings.
  IMPORT_GROUPS = ("rust",)
  MANIFEST_KINDS = ("cargo_toml",)
  BUILTIN_ROOTS = RUST_BUILTIN_ROOTS
  #: In-process structural walk (Python-style): no spawned worker —
  #: tree-sitter-rust only.
  WORKER_KIND = None

  def __init__(self, package_root, parse_ctx=None):
    super().__init__(package_root, parse_ctx)
    self._crate_name = cargo_package_name(package_root)
    self._deps = cargo_dependency_names(package_root)

  # -- lane identity (design D1) -----------------------------------------

  def lane_key(self):
    """``rust:<crate name>`` (directory name as fallback, like JS)."""
    name = self._crate_name or os.path.basename(self.package_root)
    return f"rust:{name}"

  @staticmethod
  def owns_lane_key(key):
    """Whether ``key`` is this lane's namespace (prefix-owned).

    Class-level hook (the lane decoder consults every registered
    adapter class), so no instance binding.
    """
    return isinstance(key, str) and key.startswith("rust:")

  # -- import grammar for the gate ----------------------------------------

  @staticmethod
  def is_builtin_import(raw_import, roots, system_dirs=None):
    """Whether one use root names a toolchain crate.

    Only bare first segments are consulted: ``std::io`` and ``std``
    both root at ``std``. ``crate::``/``super::``/``self::`` paths are
    never builtins (they are lane-internal by construction).
    """
    del system_dirs
    head = raw_import.split("::")[0]
    if head in ("crate", "super", "self"):
      return False
    return head in RustAdapter.BUILTIN_ROOTS or bool(
        roots) and roots[0] in RustAdapter.BUILTIN_ROOTS

  @staticmethod
  def import_roots(raw_import):
    """Ladder anchors for one flattened use root.

    Widening prefixes, longest first (``crate::util::greet::greeting``
    → ``crate::util::greet::greeting``, ``crate::util::greet``,
    ``crate::util``, ``crate``): a use path names a module prefix plus
    items inside it, and the gate's local ladder matches at whichever
    anchor a sibling module actually exports. External crates match at
    their first segment (``serde::Serialize`` → ``serde``).
    ``super::``/``self::`` keep their written form — they are
    lane-internal by construction and resolve through the same ladder
    once their module path is known.
    """
    head = raw_import.split("::")[0]
    if head in ("super", "self"):
      return (raw_import,)
    segments = [segment for segment in raw_import.split("::") if segment]
    return tuple("::".join(segments[:depth]) for depth in range(len(segments), 0, -1))

  @staticmethod
  def normalize_root(root):
    """Verbatim: crate names are case/underscore-sensitive."""
    return root

  def detect_import_roots(self, package_root):
    """Detect the crate's importable root: its own crate name.

    Evidence (manifest provenance, like the JS ``package.json`` name):
    the ``[package] name`` from Cargo.toml is what
    ``use demo_util::...`` spellings from dependent crates resolve
    against. Without a manifest name the directory name derives the
    root (``"derived"``). No source-tree scan: unlike JS (glob layout
    evidence), a Rust crate exports exactly one root — itself.
    """
    name = cargo_package_name(package_root)
    if name:
      return (name,), "manifest"
    return (os.path.basename(package_root),), "derived"

  def module_prefix(self, file_path):
    """The ``::`` module path of one file (call-graph scope candidates).

    Same minting rule the extraction used to qualify the file's
    symbols (``src/util.rs`` → ``crate::util``), so a plain-name call
    (``greeting(..)``) gets a ``crate::util::greeting`` scope
    candidate that matches the callee's qualified name. The namespace
    candidates below come from the qualified name itself; this hook
    covers the module-scope rung.
    """
    return modtree.module_path_of(file_path)

  def local_module_names(self, rel_path, package_root):
    """Module-path anchors one ``.rs`` file contributes (gate ladder).

    A file's module path (``src/util.rs`` → ``crate::util``) plus
    every ancestor sub-chain (``crate``, ``crate::util``) — the same
    prefix-widening the JS adapter does for directory chains — so
    ``crate::util::greet::greeting`` matches at its module anchor and
    ``use crate::util;`` matches the declaration root. ``crate`` is
    contributed once per crate regardless of file count.
    """
    del package_root
    module_path = modtree.module_path_of(rel_path)
    segments = module_path.split("::")
    anchors = []
    for depth in range(len(segments), 0, -1):
      anchors.append("::".join(segments[:depth]))
    return tuple(anchors)

  def include_candidates(self, raw_import, including_rel, include_dirs=()):
    """File candidates for ``mod m;``-style declarations.

    A use root spelled ``<module path>::<name>`` cannot be probed
    file-relative; the module-declaration ladder (``name.rs`` then
    ``name/mod.rs``, design D7) applies only when the gate asks for a
    *file-relative* resolution, which for Rust happens through
    ``resolve_file_relative``. Nothing is returned here so bare paths
    are never misread as file paths.
    """
    del raw_import, including_rel, include_dirs
    return ()

  def resolve_file_relative(self, raw_import, including_rel):
    """Bind ``mod m;`` declarations and crate-root-relative spellings.

    Two shapes resolve file-relative:

    * the bare last segment of a module path whose parent matches the
      including file's own module (``mod util;`` written in
      ``src/lib.rs`` → ``src/util.rs`` | ``src/util/mod.rs``);
    * ``crate::``-rooted paths, resolved against ``src/``.

    Returns the first candidate that exists on disk, else ``None``.
    """
    kind, body = use_tree.split_crate_relative(raw_import)
    if kind == "crate":
      # A path names a module prefix plus items inside it; only the
      # module prefix is a file. Probe longest-prefix-first so
      # ``crate::util::Thing`` binds ``src/util.rs`` (module ``util``)
      # and ``crate::a::b`` binds ``src/a/b.rs`` over ``src/a.rs``.
      parts = [p for p in body.split("::") if p]
      while parts:
        plain = os.path.join(modtree.SRC_DIR, *parts) + ".rs"
        nested = os.path.join(modtree.SRC_DIR, *parts, "mod.rs")
        resolved = self._existing(plain, nested)
        if resolved is not None:
          return resolved
        parts.pop()
      return None
    if kind != "bare":
      return None
    parts = [p for p in body.split("::") if p]
    if len(parts) != 1:
      return None
    # A single-segment bare path is a candidate ``mod m;`` declaration
    # only when the including file's module would plausibly declare it;
    # the mod ladder handles both layout styles (design D7).
    candidates = modtree.mod_file_candidates(including_rel, parts[0])
    return self._existing(*candidates)

  def _existing(self, *candidates):
    """First candidate that exists under the package root, else ``None``."""
    for candidate in candidates:
      if os.path.isfile(os.path.join(self.package_root, candidate)):
        return candidate.replace(os.sep, "/")
    return None

  def session_import_groups(self, raw_imports):
    """Raw spellings under the single ``rust`` group.

    The structural walk records every use leaf's flattened path in one
    group; the session path must agree so the gate sees identical
    strings from either path (this adapter is in-process,
    WORKER_KIND is ``None``, but the hook keeps the contract explicit).
    """
    return {"rust": list(raw_imports)}

  @staticmethod
  def interpretation(record, package):
    """Import snippet derived from the package's use roots."""
    coordinates = record.get("coordinates") or {}
    relative_path = coordinates.get("relative_path") or ""
    if not relative_path:
      return None
    module_path = modtree.module_path_of(relative_path)
    qualified_name = record.get("qualified_name") or ""
    leaf = qualified_name.rsplit("::", 1)[-1]
    body = module_path
    if module_path.startswith("crate::"):
      body = module_path[len("crate::"):]
    elif module_path == "crate":
      body = "self"
    if not leaf or leaf == body.rsplit("::", 1)[-1]:
      return f"use {body};"
    return f"use {body}::{leaf};"

  # -- parsing ------------------------------------------------------------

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
    """Structural walk of one file: items, impl blocks, uses, modules."""
    source = content.encode("utf-8")
    try:
      tree = parser.parse(source)
    except Exception as exc:
      raise ParseError(f"The tree-sitter parser failed on {file_path}: {exc}") from exc
    root = tree.root_node
    comments = self._comment_index(root, source)
    module_path = modtree.module_path_of(file_path)
    symbols = []
    uses = []
    #: Local binding name -> bound use path (alias-aware). Bare callees
    #: resolve through this map: Rust name lookup is per-file
    #: import-driven, not module-scope-driven like Python.
    bindings = {}
    for node in root.named_children:
      if node.type == "use_declaration":
        for root_path, alias in self._flatten_use(node, source):
          # Rust name lookup is per-file import-driven: the local
          # binding name (alias or path leaf) is what bare callees
          # resolve through, and the bound path is the graph-side
          # qualified name (design D3/D4).
          uses.append(root_path)
          bindings[alias or root_path.rsplit("::", 1)[-1]] = root_path
        continue
      if node.type in ("mod_item", "mod_declaration"):
        symbols.extend(
            self._extract_module(node, source, file_path, module_path, comments,
                                 bindings))
        continue
      if node.type == "impl_item":
        symbols.extend(
            self._extract_impl(node, source, file_path, module_path, comments,
                               bindings))
        continue
      if node.type in _ITEM_TYPES:
        symbols.extend(
            self._extract_item(node,
                               source,
                               file_path,
                               module_path,
                               comments,
                               bindings,
                               parent_path=None))
    header = self._collect_header(root, source)
    return ParseResult(
        symbols=symbols,
        module_imports=ModuleImports.build(imports={"rust": uses}),
        module_header=header,
    )

  # -- extraction ---------------------------------------------------------

  def _extract_item(self,
                    node,
                    source,
                    file_path,
                    module_path,
                    comments,
                    bindings,
                    parent_path=None):
    """One top-level item → symbol(s); structs/enums add members."""
    name_node = node.child_by_field_name("name")
    name = _node_text(name_node, source).strip() if name_node else ""
    if not name:
      return []
    qualified = self._qualified(module_path, name, parent_path)
    symbol = ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind=_KIND_BY_NODE.get(node.type, "global"),
        qualified_name=qualified,
        signature=self._signature_of(node, name, source),
        relative_path=file_path,
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        ast_hash=self.normalized_hash(node, source),
        docstring="",
        leading_comments=preceding_block(comments, node.start_point[0]),
        parent_symbol_id=None,
        calls=tuple(self._collect_calls(node, source, bindings)),
        dynamic_calls=(),
        keywords=(),
    )
    extra = []
    if node.type == "enum_item":
      extra.extend(
          self._enum_members(node, symbol, qualified, source, file_path, comments))
    return [symbol, *extra]

  def _enum_members(self, node, parent_symbol, qualified, source, file_path, comments):
    """Enum variants as member symbols (``Color.Red``), mirroring C++/TS."""
    members = []
    body = node.child_by_field_name("body")
    if body is None:
      return members
    for child in body.named_children:
      if child.type not in ("identifier", "enum_variant"):
        continue
      variant_node = child.child_by_field_name("name") or child
      member_name = _node_text(variant_node, source).strip()
      if not member_name:
        continue
      member_qualified = f"{qualified}::{member_name}"
      members.append(
          ExtractedSymbol(
              symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                       qualified_name=member_qualified),
              kind="global",
              qualified_name=member_qualified,
              signature=f"{parent_symbol.qualified_name.rsplit('::', 1)[-1]}::"
              f"{member_name}",
              relative_path=file_path,
              start_line=child.start_point[0] + 1,
              end_line=child.end_point[0] + 1,
              ast_hash=self.normalized_hash(child, source),
              docstring="",
              leading_comments=preceding_block(comments, child.start_point[0]),
              parent_symbol_id=None,
              calls=(),
              dynamic_calls=(),
              keywords=(),
          ))
    del parent_symbol
    return members

  def _extract_impl(self, node, source, file_path, module_path, comments, bindings):
    """``impl`` block → one symbol per method, qualified ``Type::method``.

    Trait impls keep the same qualification: call sites name
    ``Type::method`` (methods are reached through the type), and the
    signature records ``impl Trait for Type`` so the trait link stays
    visible without a second symbol row (design D5's no-duplicates
    principle applied to trait surfaces).

    Methods carry ``parent_symbol_id`` pointing at the type symbol
    (the model requires it for kind ``method``). When the impl's type
    is declared in this crate, the parent id is emitted as
    ``|<module>::<Type>`` and the graph stage's ``with_package_id``
    rebinding resolves it to the real row. Foreign types
    (``impl std::fmt::Display for Config``) have no in-crate row, so
    the parent id is still minted from the type path — resolution
    upstream simply never matches it, which the model permits.
    """
    type_node = node.child_by_field_name("type")
    trait_node = node.child_by_field_name("trait")
    type_text = _node_text(type_node, source).strip() if type_node else ""
    if not type_text:
      return []
    trait_text = _node_text(trait_node, source).strip() if trait_node else ""
    prefix = self._qualified(module_path, type_text, None)
    parent_id = ExtractedSymbol.make_symbol_id(package_id="", qualified_name=prefix)
    methods = []
    body = node.child_by_field_name("body")
    if body is None:
      return methods
    for child in body.named_children:
      if child.type not in ("function_item", "function_signature_item"):
        continue
      name_node = child.child_by_field_name("name")
      name = _node_text(name_node, source).strip() if name_node else ""
      if not name:
        continue
      qualified = f"{prefix}::{name}"
      signature = f"fn {name}"
      if trait_text:
        signature = f"impl {trait_text} for {type_text}: fn {name}"
      methods.append(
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
              parent_symbol_id=parent_id,
              calls=tuple(self._collect_calls(child, source, bindings)),
              dynamic_calls=(),
              keywords=(),
          ))
    return methods

  def _extract_module(self, node, source, file_path, module_path, comments, bindings):
    """``mod m { .. }`` → module symbol + recursive child extraction.

    ``mod m;`` declarations also land here (no body): they record the
    declaration symbol; the gate binds them to their files through
    ``resolve_file_relative`` (design D7).
    """
    name_node = node.child_by_field_name("name")
    name = _node_text(name_node, source).strip() if name_node else ""
    if not name:
      return []
    qualified = self._qualified(module_path, name, None)
    module_symbol = ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind="module",
        qualified_name=qualified,
        signature=f"mod {name}",
        relative_path=file_path,
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        ast_hash=self.normalized_hash(node, source),
        docstring="",
        leading_comments=preceding_block(comments, node.start_point[0]),
        parent_symbol_id=None,
        calls=(),
        dynamic_calls=(),
        keywords=(),
    )
    children = []
    body = node.child_by_field_name("body")
    if body is not None:
      child_module = qualified
      for child in body.named_children:
        if child.type == "use_declaration":
          # Nested uses belong to the file's import surface; the module
          # path prefix is honored by the resolver, not re-recorded.
          continue
        if child.type in ("mod_item", "mod_declaration"):
          children.extend(
              self._extract_module(child, source, file_path, child_module, comments))
          continue
        if child.type == "impl_item":
          children.extend(
              self._extract_impl(child, source, file_path, child_module, comments,
                                 bindings))
          continue
        if child.type in _ITEM_TYPES:
          children.extend(
              self._extract_item(child,
                                 source,
                                 file_path,
                                 module_path,
                                 comments,
                                 bindings,
                                 parent_path=qualified))
    return [module_symbol, *children]

  def _flatten_use(self, node, source):
    """All flattened roots of one ``use_declaration`` (design D3).

    The use tree sits in the ``argument`` field for private uses; a
    ``pub use`` re-export wraps the tree without that field, so the
    first named child is the fallback (the ``visibility_modifier``
    sibling is not named-child-extracted — it is skipped by the
    named_children walk only when a real tree node exists).
    """
    argument = node.child_by_field_name("argument")
    if argument is None:
      for child in node.named_children:
        if child.type != "visibility_modifier":
          argument = child
          break
    if argument is None:
      return []
    return [(root, alias)
            for root, alias in use_tree.flatten_use_tree(argument, source)
            if root]

  # -- header -------------------------------------------------------------

  def _collect_header(self, root, source):
    """ModuleHeader with use lines (crate docs surface via symbols)."""
    import_lines = [
        _node_text(node, source).strip()
        for node in root.named_children
        if node.type == "use_declaration"
    ]
    return ModuleHeader(
        import_lines=import_lines,
        bindings=[],
        constants=[],
    )

  def _collect_calls(self, node, source, bindings):
    """Statically-spelled callees inside one item body (CallEdges).

    Walks the item's subtree collecting ``call_expression`` heads:
    a ``scoped_identifier`` callee (``Config::demo()``,
    ``std::mem::swap(..)``) is a path call with kind ``namespace`` (the
    graph's as-written rung matches Rust's own name lookup); a bare
    ``identifier`` callee is a plain call. ``self.method()`` is a
    ``self``-kind dynamic call (resolved to the enclosing type by the
    graph). Nested function items are skipped — their calls belong to
    *their* symbols (extracted separately), matching the JS adapter.
    """
    calls = []
    stack = [node]
    while stack:
      current = stack.pop()
      for child in current.named_children:
        if child.type == "function_item":
          continue
        if child.type == "call_expression":
          callee = child.child_by_field_name("function")
          if callee is not None:
            if callee.type in ("scoped_identifier", "scoped_type_identifier"):
              calls.append(
                  CallEdge(callee_name=_node_text(callee, source).strip(),
                           call_kind="namespace"))
            elif callee.type == "identifier":
              name = _node_text(callee, source).strip()
              # A bare callee resolves through the file's use-tree
              # bindings (Rust name lookup is import-driven). A bound
              # name emits as kind ``namespace`` with the full bound
              # path — the graph's as-written rung matches it exactly;
              # unbound names (same-module fns, macros) stay plain and
              # resolve through the caller's module scope.
              bound = bindings.get(name)
              if bound:
                calls.append(CallEdge(callee_name=bound, call_kind="namespace"))
              else:
                calls.append(CallEdge(callee_name=name, call_kind="plain"))
        stack.append(child)
    return calls

  # -- helpers ------------------------------------------------------------

  @staticmethod
  def _qualified(module_path, name, parent_path):
    """Join module path, optional parent, and item name with ``::``."""
    base = parent_path or module_path
    return f"{base}::{name}" if base else name

  def _signature_of(self, node, name, source):
    """Short declaration text (the item header, body excluded)."""
    text = _node_text(node, source).strip()
    head = text.split("{", 1)[0].strip()
    if not head:
      head = text
    if len(head) > 120:
      head = head[:117] + "..."
    return head or name

  def _comment_index(self, root, source):
    """Line comments (``///`` docs and ``//`` notes) as comment tuples.

    Single-line comments carry ``(start, end, normalized_lines)`` with
    start == end — the ``preceding_block`` adjacency contract.
    """
    comments = []
    stack = [root]
    while stack:
      node = stack.pop()
      if node.type == "line_comment":
        line = node.start_point[0]
        comments.append((line, line, normalize_cpp_comment(_node_text(node, source))))
        continue
      stack.extend(node.named_children)
    comments.sort(key=lambda item: item[0])
    return comments
