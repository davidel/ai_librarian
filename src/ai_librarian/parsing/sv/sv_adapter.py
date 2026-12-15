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

Session elaboration (``REQUIRES_SESSION_PARSE`` True): SV packages
parse through the isolated slang (pyslang) session in a spawned
child (see ``parsing/sv/sv_session.py``), which elaborates the whole
package once and attributes every symbol to its definition file.
The tree-sitter collector remains as the *syntax fallback* for
files the session cannot cover (crash/exception path, Q3) and for
the uncovered-file ladder in the parse stage; ``extract_file``
keeps the per-file structural contract for those callers. pyslang is
lazy-imported inside the parse child only — the parent process
probes ``SESSION_MODULE`` availability without importing it.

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

from ai_librarian.models import ModuleImports
from ai_librarian.parsing.base import (
    LanguageAdapter,
    ModuleHeader,
    ParseError,
    ParseResult,
    _node_text,
    register_adapter,
)
from ai_librarian.parsing.comments import normalize_cpp_comment
from ai_librarian.parsing.sv.sv_collector import _COMMENT_NODES, _Collector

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


_DEFINE_RE = re.compile(r"^[A-Za-z_]\w*(=[^\s+]*)?$")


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
  REQUIRES_SESSION_PARSE = True
  SESSION_BACKEND = "pyslang"
  #: Session capability module probed (never imported) by the parent
  #: process; the parse child imports it lazily inside the SLANG
  #: branch only.
  SESSION_MODULE = "pyslang"

  @staticmethod
  def session_import_groups(raw_imports):
    """Split session spellings into the two SV import groups.

    The slang session records every raw spelling a file depends on
    (`include "x.svh"`` paths and ``pkg::item`` / ``pkg::*`` package
    imports) as one flat list; the split mirrors the structural
    collector's groups exactly: spellings containing ``::`` are
    package imports (``sv_import``), everything else is an include
    (``sv_include``). Order and duplicates are preserved per group so
    the gate sees identical spellings from either path.

    Args:
      raw_imports: Raw spellings exactly as the session recorded
        them for one file.

    Returns:
      dict[str, list]: Import group name -> spellings, keyed by the
      adapter's `IMPORT_GROUPS` names.
    """
    groups = {"sv_include": [], "sv_import": []}
    for raw in raw_imports:
      key = "sv_import" if "::" in raw else "sv_include"
      groups[key].append(raw)
    return groups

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

    Order is manifest order (Q1): the first filelist (sorted path)
    contributes entries in line order; later filelists append theirs,
    deduplicated keeping the first occurrence. Bare-basename
    directory expansions append at detection order after the
    explicit entries. Callers that need a set must sort themselves.
    """
    del manifests
    ordered = []
    declared = set()

    def _add(rel):
      if rel not in declared:
        declared.add(rel)
        ordered.append(rel)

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
            _add(posix)
    if not declared:
      return None
    on_disk = set(self._tree_files())
    declared &= on_disk
    ordered = [rel for rel in ordered if rel in declared]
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
          _add(candidate)
    if not declared:
      return None
    return tuple(ordered)

  def declared_defines(self):
    """``+define+`` values from every filelist under the package root.

    Order is detection order (filelist paths sorted, lines in order),
    deduplicated keeping the first occurrence. Values are the raw
    ``NAME`` / ``NAME=value`` texts slang's preprocessor consumes;
    empty, absolute (``+define+/abs`` — nonsense), and
    parent-escaping values are dropped. Cached — the filelist scan
    is shared with `_declared_include_dirs`.
    """
    return self._filelist_options()["defines"]

  def declared_include_dirs(self):
    """Filelist ``+incdir+`` dirs, on-disk and contained, first-seen order.

    Public counterpart of `_declared_include_dirs` for the session
    request builder: only dirs that exist under the package root
    (normalized, no ``..`` escapes) are returned, in detection order.
    """
    return self._filelist_options()["include_dirs"]

  def _filelist_options(self):
    """Parsed ``+define+`` / ``+incdir+`` values from all filelists.

    One scan over every ``.f``/``.filelist`` under the package root
    (sorted paths, lines in order) tokenizes ``+define+``/``+incdir+``
    options (``+opt+val1+val2`` chains split on ``+``). Values are
    validated: empty dropped; absolute paths and ``../`` escapes
    dropped for dirs; defines validated as ``NAME`` or ``NAME=value``
    with an identifier name. Both lists are deduplicated keeping
    the first occurrence. Cached on the instance.
    """
    cached = getattr(self, "_filelist_options_cache", None)
    if cached is not None:
      return cached
    defines = []
    incdirs = []
    for rel in self._tree_files():
      if not (rel.endswith(".f") or rel.endswith(".filelist")):
        continue
      try:
        text = self._read(rel)
      except OSError:
        continue
      base_dir = os.path.dirname(rel)
      for token in text.replace("\n", " ").split():
        if token.startswith("+define+"):
          value = token[len("+define+"):].strip()
          for part in value.split("+"):
            part = part.strip()
            if part and _DEFINE_RE.match(part):
              defines.append(part)
        elif token.startswith("+incdir+"):
          value = token[len("+incdir+"):].strip()
          for part in value.split("+"):
            part = part.strip()
            if not part or os.path.isabs(part):
              continue
            joined = os.path.normpath(os.path.join(base_dir, part)) \
              if base_dir else os.path.normpath(part)
            if joined.startswith("../") or joined == ".." or os.path.isabs(joined):
              continue
            if os.path.isdir(os.path.join(self.package_root, *joined.split("/"))):
              incdirs.append(joined.replace(os.sep, "/"))
    options = {
        "defines": tuple(dict.fromkeys(defines)),
        "include_dirs": tuple(dict.fromkeys(incdirs)),
    }
    self._filelist_options_cache = options
    return options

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
    collector = _Collector(file_path, content, comments, type(self))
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
