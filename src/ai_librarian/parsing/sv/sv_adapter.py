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
import re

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

#: Declared-name scan for root detection: ``package``/``module``/
#: ``interface`` declarations' leading identifiers. A regex scan is
#: honest here — detection only needs the *set of names*, and a full
#: parse per file at adapter-init time would double parse cost; the
#: grammar-level names come from extraction, this only seeds roots.
_DECLARED_NAME_RE = re.compile(
    r"(?m)^[ \t]*(?:package|module|interface)[ \t]+([A-Za-z_][A-Za-z0-9_$]*)")


def _declared_names_in(text):
  """Declared package/module/interface names in one source text."""
  return tuple(sorted(set(_DECLARED_NAME_RE.findall(text))))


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
    path (include anchors, mirroring the C++ adapter) *plus* the
    declared package/module/interface names the file itself declares,
    so ``import pkg::*`` resolves on the gate's local rung by name.
    Trade-off: name-based locality returns ``(INTERNAL, None)`` where
    the indexed rung would return ``(INTERNAL, package:<id>)`` — the
    target pointer is lost for in-package declarations, which is the
    price of resolving without indexing the provider first.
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
  def detect_import_roots(package_root):
    """Declared package/module/interface names in the tree.

    SV names are *declared*, never derived from paths: every
    ``package`` name (plus ``module``/``interface`` names, for
    instantiation locality) found in the package's SV sources is a
    root. Include search directories are *not* roots (they are ladder
    state — see ``include_candidates``); origin is ``"observed"`` for
    declaration-derived names, ``"unknown"`` for a tree with no SV
    declarations. Sorted for determinism.
    """
    names = set()
    for dirpath, dirnames, filenames in os.walk(package_root):
      dirnames.sort()
      for name in sorted(filenames):
        if not name.endswith(SvAdapter.EXTENSIONS):
          continue
        try:
          with open(os.path.join(dirpath, name), encoding="utf-8",
                    errors="replace") as handle:
            text = handle.read()
        except OSError:
          continue
        names.update(_DECLARED_NAME_RE.findall(text))
    if not names:
      return (), "unknown"
    return tuple(sorted(names)), "observed"

  def local_module_names(self, rel_path, package_root):
    """Anchors one SV file contributes: path chains + declared names.

    `` `include `` resolution is path-based, so a file at
    ``rtl/pkg/defs.svh`` anchors the chain ``rtl/pkg/defs.svh`` plus
    its directory prefixes (mirroring the C++ adapter). The names the
    file itself declares (``package core_pkg;``, ``module top;`` …)
    are contributed too, so ``import core_pkg::*`` and module
    instantiations resolve on the gate's local rung by *name*.
    """
    del package_root
    names = []
    parts = [p for p in rel_path.split("/") if p]
    for i in range(len(parts), 0, -1):
      names.append("/".join(parts[:i]))
    declared = _declared_names_in(self._read(rel_path))\
      if rel_path.endswith(self.EXTENSIONS) else ()
    return tuple(dict.fromkeys([*names, *declared]))

  def include_candidates(self, raw_import, including_rel, include_dirs=()):
    """Ordered candidates for one `` `include `` spelling (the ladder).

    Rungs, in try-order:

    1. includer-directory-relative (the C-preprocessor quote form);
    2. package-root-relative spelling;
    3. each declared include root (filelist ``+incdir+`` dirs, in
       detection order — trusted, first match wins);
    4. unique-basename search, bare spellings only — the single
       same-basename file anywhere in the tree (this is where the
       gate's former TEMPORARY fallback lives now, scoped to this
       adapter). Ambiguous basenames never resolve on this rung.

    All candidates are containment-checked against the package root;
    a candidate escaping via ``..`` is dropped. Existence is *not*
    consulted here beyond tree enumeration for rung 4 — the gate
    owns existence against its parse results.

    Returns:
      tuple[str, ...]: Contained workspace-relative POSIX paths.
    """
    if "::" in raw_import or not raw_import:
      return ()
    ordered = []
    seen = set()

    def _add(candidate):
      posix = candidate.replace(os.sep, "/")
      if (posix.startswith("../") or posix == ".." or posix.startswith("/") or
          posix in seen):
        return
      seen.add(posix)
      ordered.append(posix)

    base_dir = os.path.dirname(including_rel)
    if base_dir:
      _add(os.path.normpath(os.path.join(base_dir, raw_import)))
    _add(os.path.normpath(raw_import))
    for include_dir in self._declared_include_dirs():
      _add(os.path.normpath(os.path.join(include_dir, raw_import)))
    if "/" not in raw_import and "\\" not in raw_import:
      matches = [
          rel for rel in self._tree_files() if os.path.basename(rel) == raw_import
      ]
      if len(matches) == 1:
        _add(matches[0])
    return tuple(ordered)

  def declared_source_files(self, manifests):
    """Filelist-declared members (``.sv``/``.svh`` paths) from ``.f`` files.

    Each filelist under the package root contributes its non-directive
    lines: ``+incdir+``/``+define+``/option lines and comments are
    skipped, plain path lines (relative to the filelist's directory or
    absolute under the root) are kept when they name an existing SV
    ``None`` when no filelist declares any member — the tree
    walk then stands. Include-reached headers (``.svh`` pulled in by
    `` `include ``) are admitted later by the parse stage's
    reachability pass, not here.

    A filelist naming bare basenames (no directory part) declares
    its own directory's SV surface: bare names only resolve against
    a working directory, and the filelist's directory is that
    directory (``rtl/ibex_core.f`` enumerates the ``rtl/`` design
    surface this way). Path-qualified entries declare only
    themselves.
    """
    del manifests
    declared = set()
    for rel in self._tree_files():
      if not (rel.endswith(".f") or rel.endswith(".filelist")):
        continue
      try:
        text = self._read(rel)
      except OSError:
        continue
      base_dir = os.path.dirname(rel)
      for line in text.splitlines():
        entry = line.strip()
        if not entry or entry.startswith("//") or entry.startswith("+"):
          continue
        if entry.startswith("-"):
          continue
        entry = entry.split()[0]
        # Filelists in the wild anchor entries both ways: relative
        # to the filelist's own directory, and relative to the
        # package root. Try both; containment rejects escapes.
        candidates = [
            os.path.normpath(entry),
            os.path.normpath(os.path.join(base_dir, entry)),
        ]
        for candidate in candidates:
          posix = candidate.replace(os.sep, "/")
          if posix.startswith("../") or posix == ".." or posix.startswith("/"):
            continue
          if posix.endswith(self.EXTENSIONS):
            declared.add(posix)
    if not declared:
      return None
    on_disk = set(self._tree_files())
    declared &= on_disk
    # Bare-basename members declare their filelist directory's whole
    # SV surface (see docstring): re-scan for such filelists.
    for rel in self._tree_files():
      if not (rel.endswith(".f") or rel.endswith(".filelist")):
        continue
      try:
        text = self._read(rel)
      except OSError:
        continue
      bare = False
      for line in text.splitlines():
        entry = line.strip()
        if not entry or entry.startswith("//") or entry.startswith("+"):
          continue
        if entry.startswith("-"):
          continue
        entry = entry.split()[0]
        if "/" not in entry and "\\" not in entry and not entry.startswith("$"):
          bare = True
          break
      if not bare:
        continue
      base_dir = os.path.dirname(rel)
      for candidate in on_disk:
        if os.path.dirname(candidate) == base_dir and candidate.endswith(
            self.EXTENSIONS):
          declared.add(candidate)
    if not declared:
      return None
    return tuple(sorted(declared))

  def _declared_include_dirs(self):
    """Filelist-declared ``+incdir+`` dirs, in detection order (cached)."""
    cached = getattr(self, "_declared_include_dirs_cache", None)
    if cached is not None:
      return cached
    declared = []
    for rel in self._tree_files():
      if rel.endswith(".f") or rel.endswith(".filelist"):
        try:
          text = self._read(rel)
        except OSError:
          continue
        for line in text.splitlines():
          line = line.strip()
          if line.startswith("+incdir+"):
            declared.append(line[len("+incdir+"):].strip())
    declared = [d for d in declared if d and not os.path.isabs(d)]
    declared.sort(key=lambda d: (d.count("/"), d))
    dirs = tuple(dict.fromkeys(declared))
    self._declared_include_dirs_cache = dirs
    return dirs

  def _tree_files(self):
    """All files under the bound package root, POSIX-relative, sorted."""
    cached = getattr(self, "_tree_files_cache", None)
    if cached is not None:
      return cached
    files = []
    for dirpath, dirnames, filenames in os.walk(self.package_root):
      dirnames.sort()
      for name in sorted(filenames):
        full = os.path.join(dirpath, name)
        files.append(os.path.relpath(full, self.package_root).replace(os.sep, "/"))
    files.sort()
    self._tree_files_cache = tuple(files)
    return self._tree_files_cache

  def _read(self, rel):
    with open(os.path.join(self.package_root, *rel.split("/")),
              encoding="utf-8",
              errors="replace") as handle:
      return handle.read()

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
  def owns_lane_key(root):
    """Whether ``root`` is an ``"sv:"``-prefixed lane key (see `lane_key`)."""
    return root.startswith("sv:")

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
            bindings=collector.bindings,
            guarded=collector.guarded_includes,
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
            ast_hash=SvAdapter.normalized_hash(node, self.source),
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
            ast_hash=SvAdapter.normalized_hash(node, self.source),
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
            ast_hash=SvAdapter.normalized_hash(node, self.source),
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
