"""Slang (pyslang) elaboration session for SystemVerilog packages.

Child-side only: imported exclusively by ``parsing.worker``'s slang
branch, so the parent process never loads pyslang (the isolation
rule mirrors libclang). One session = one package: per-file syntax
trees (fresh preprocessor state per file, manifest order verbatim)
feed one ``Compilation`` with ``IgnoreUnknownModules``; elaborated
definitions are emitted once per source declaration (qualified name
+ definition file + span — the identity model the tree-sitter
collector established), macro-generated declarations materialize
from the same trees, and elaborated call targets fill
``CallEdge.resolved_target``/``declared_path``.

Failure policy (Q3): best-effort — whatever elaboration produced is
used despite diagnostics; only an in-process crash or an empty
result falls back to a syntax-only CST walk over the same trees.
A hard worker death stays a failure payload upstream.

``ast_hash`` is the SHA-256 of the symbol's CST JSON in ``NoTrivia``
mode (format/comment-invariant, token-sensitive, post-expansion);
one-time en-masse invalidation vs. the tree-sitter hash is accepted
(Q7). ``leading_comments`` are reproduced from token trivia with
today's adjacency semantics (Q9).
"""

import hashlib
import os
import time

from ai_librarian.models import CallEdge, ExtractedSymbol
from ai_librarian.parsing.comments import normalize_cpp_comment, preceding_block
from ai_librarian.parsing.proto import ParseOutcome, ResolveEvent

_BACKEND_LABEL = "slang-session"
_SIGNATURE_LIMIT = 120

# Elaborated SymbolKind name -> emitted kind (Q10: today's set exactly).
# programs/checkers/classes/configs all surface as "class"; everything
# else elaborated (typedefs, variables, ports, parameters, DPI extern
# prototypes, instances) is resolution-only and never emitted.
_CLASS_KINDS = frozenset(("ClassType", "Program", "Checker", "Config"))
_PACKAGE_KINDS = frozenset(("Package",))
_INTERFACE_KINDS = frozenset(("Interface",))

# CST declaration syntax -> emitted kind (syntax walk / macro pass).
_CST_KINDS = {
    "ModuleDeclarationSyntax": "module",
    "InterfaceDeclarationSyntax": "interface",
    "PackageDeclarationSyntax": "package",
    "ProgramDeclarationSyntax": "class",
    "CheckerDeclarationSyntax": "class",
    "ClassDeclarationSyntax": "class",
    "ConfigDeclarationSyntax": "class",
    "FunctionDeclarationSyntax": "function",
    "TaskDeclarationSyntax": "function",
    # Prototype wrappers (gap #2): these nodes wrap a
    # FunctionPrototypeSyntax/TaskPrototypeSyntax and never elaborate
    # to emitted rows, so the syntax walk owns them.
    "DPIImportSyntax": "PROTO",
    "ExternInterfaceMethodSyntax": "PROTO",
    "ClassMethodPrototypeSyntax": "PROTO",
}

# Wrapper node type -> attribute holding the inner prototype node.
_PROTO_WRAPPERS = {
    "DPIImportSyntax": "method",
    "ExternInterfaceMethodSyntax": "prototype",
    "ClassMethodPrototypeSyntax": "prototype",
}


def _kind_suffix(kind):
  """Last dot-segment of a slang kind string (``SubroutineSymbol``)."""
  return str(kind).rsplit(".", 1)[-1]


def _lexical_join(parts):
  """``::``-join of non-empty scope parts (the identity convention)."""
  return "::".join(p for p in parts if p)


def _scope_parts(sym):
  """Lexical scope parts for a symbol (qualified name = join + name).

  Derived from ``lexicalPath`` with instance separators normalized
  to ``::``: elaborated paths mix ``::`` (declaration scopes) and
  ``.`` (instance descent), while this codebase's identity model
  joins every nesting level with ``::`` (``top::helper``,
  ``pkg::pf``). Instance copies of a definition are never emitted
  (the caller walks top-level bodies only), so the first-seen path
  is the declaring path.
  """
  path = str(getattr(sym, "lexicalPath", "") or "")
  if not path:
    return []
  return [p for p in path.replace(".", "::").split("::") if p]


def _target_qualified(sub):
  """Declared qualified path for a resolved call target, or "".

  ``::``-joined lexical scopes + name, matching the emitted
  symbols' ``qualified_name`` so graph resolution binds edges to
  the emitted records.
  """
  if sub is None:
    return ""
  try:
    if not (getattr(sub, "name", "") or ""):
      return ""
    return _lexical_join(_scope_parts(sub))
  except Exception:
    return ""


def _target_declared_file(sm, sub):
  """Definition file (package-relative) of a resolved target, or None."""
  if sub is None:
    return None
  syn = getattr(sub, "syntax", None)
  if syn is None:
    return None
  try:
    return sm.getFileName(syn.sourceRange.start)
  except Exception:
    return None


def _is_stub_target(sub):
  """True when a call's ``subroutine`` is an unresolved placeholder."""
  if sub is None:
    return True
  try:
    return not str(getattr(sub, "name", "") or "")
  except Exception:
    return True


def _slice_source(lines_text, start_loc, end_loc):
  """Raw source slice for a slang location pair (buffer offsets)."""
  try:
    return lines_text[start_loc.offset:end_loc.offset]
  except Exception:
    return ""


def _span_text(sm, rng):
  """Source text of a syntax span via the SourceManager buffers."""
  try:
    buffer_text = sm.getSourceText(rng.start.buffer)
    return buffer_text[rng.start.offset:rng.end.offset]
  except Exception:
    return ""


def _signature_of(text):
  """One-line header to the first ``;``, whitespace-collapsed, capped."""
  header = " ".join(text.split(";", 1)[0].split())
  if len(header) > _SIGNATURE_LIMIT:
    return header[:_SIGNATURE_LIMIT - 3] + "..."
  return header


def _cst_hash(node):
  """SHA-256 of the CST ``NoTrivia`` JSON for a syntax subtree (Q7)."""
  from pyslang.syntax import CSTJsonMode

  payload = node.to_json(mode=CSTJsonMode.NoTrivia)
  return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _comment_index(sm, trees, texts):
  """Per-buffer comment index: rel -> [(start0, end0, lines)].

  Token trivia is unreliable for this (slang folds comments next to
  directives into directive trivia), so comments are harvested from
  the buffer text directly: line comments (``//...``) and block
  comments (``/*...*/``) are located by scanning each line, then
  normalized through the shared ``normalize_cpp_comment``. Lines
  are 0-based, matching ``preceding_block``'s contract (Q9).
  """
  index = {}
  for rel, text in texts.items():
    entries = []
    lines = text.split("\n")
    in_block = False
    block_start = 0
    block_raw = []
    for lineno, line in enumerate(lines):
      if in_block:
        block_raw.append(line)
        if "*/" in line:
          raw = "\n".join(block_raw)
          entries.append((block_start, lineno, normalize_cpp_comment(raw)))
          in_block = False
          block_raw = []
        continue
      stripped = line.lstrip()
      if stripped.startswith("/*"):
        if "*/" in stripped[2:]:
          entries.append((lineno, lineno, normalize_cpp_comment(stripped)))
        else:
          in_block = True
          block_start = lineno
          block_raw = [line]
        continue
      if stripped.startswith("//"):
        entries.append((lineno, lineno, normalize_cpp_comment(stripped)))
    if in_block and block_raw:
      entries.append(
          (block_start, len(lines) - 1, normalize_cpp_comment("\n".join(block_raw))))
    if entries:
      index[rel] = entries
  return index


def _leading_comments(sm, syntax, rel, def_line0, comment_index):
  """Leading comment block for a definition (Q9, shared adjacency)."""
  entries = comment_index.get(rel) if comment_index else None
  if not entries:
    return ""
  return preceding_block(entries, def_line0)


def _name_text(name_node, sm):
  """Text of a CST name (``IdentifierNameSyntax`` node or Token).

  Identifier nodes carry their text on an ``identifier`` token
  (``rawText``); macro-substituted arguments slice to empty text
  from their (expansion-site) offsets, so the token is the robust
  source. Header names arrive as bare tokens directly. Scoped
  names (``C::ef`` out-of-class definitions) join their segment
  identifiers with ``::``.
  """
  if name_node is None:
    return ""
  if isinstance(name_node, str):
    return name_node
  if type(name_node).__name__ == "ScopedNameSyntax":
    parts = []
    for seg in getattr(name_node, "members", []) or ():
      seg_text = _name_text(seg, sm)
      if seg_text:
        parts.append(seg_text)
    if parts:
      return "::".join(parts)
  ident = getattr(name_node, "identifier", None)
  if ident is not None:
    raw = getattr(ident, "rawText", None)
    if raw:
      return raw.strip()
  raw = getattr(name_node, "rawText", None)
  if raw:
    return raw.strip()
  try:
    rng = name_node.sourceRange
    return _span_text(sm, rng).strip()
  except Exception:
    return ""


def _decl_name_cst(node, sm):
  """Declared name of a CST declaration node.

  Function/task names live at ``prototype.name``; module/interface/
  package/class names live in their header members (``header.name``
  or a ``*HeaderSyntax`` member's ``name``). ``name`` on the node
  itself is tried first for shapes that expose it directly.
  """
  direct = getattr(node, "name", None)
  if direct:
    text = _name_text(direct, sm)
    if text:
      return text
  proto = getattr(node, "prototype", None)
  if proto is not None:
    text = _name_text(getattr(proto, "name", None), sm)
    if text:
      return text
  method = getattr(node, "method", None)
  if method is not None:
    text = _name_text(getattr(method, "name", None), sm)
    if text:
      return text
  header = getattr(node, "header", None)
  if header is not None:
    text = _name_text(getattr(header, "name", None), sm)
    if text:
      return text
  for member in getattr(node, "members", []) or ():
    if type(member).__name__.endswith("HeaderSyntax"):
      text = _name_text(getattr(member, "name", None), sm)
      if text:
        return text
  return ""


def _proto_kind(node, sm):
  """Emitted kind for a prototype wrapper node ("function"/"task").

  The inner prototype node carries a ``name`` plus either a
  ``header`` with a ``name`` or a direct ``name``; the function/task
  split comes from the inner node's runtime type. Returns "" when
  the wrapper shape is not recognised.
  """
  inner = None
  for attr in ("method", "prototype"):
    inner = getattr(node, attr, None)
    if inner is not None:
      break
  if inner is None:
    return ""
  tname = type(inner).__name__
  if "Task" in tname:
    return "task"
  if "Function" in tname:
    return "function"
  return ""


def _cst_has_body(node):
  """Whether a CST function/task declaration carries a body statement.

  Definitions end on ``endfunction``/``endtask``; prototypes end on
  ``;``. The last token decides — attribute/member probes proved
  unreliable (empty bodies expose neither).
  """
  try:
    last_kind = str(getattr(node.getLastToken(), "kind", ""))
  except Exception:
    return False
  return "EndFunctionKeyword" in last_kind or "EndTaskKeyword" in last_kind


def _is_typedef_fn(node):
  """True when a FunctionDeclaration sits inside a TypedefDeclaration."""
  parent = getattr(node, "parent", None)
  while parent is not None:
    if type(parent).__name__ == "TypedefDeclarationSyntax":
      return True
    parent = getattr(parent, "parent", None)
  return False


class _Emitter:
  """Accumulates emitted symbols keyed by identity (name+file+span)."""

  def __init__(self):
    self.by_key = {}
    self.order = []

  def _key(self, qualified, rel, start_line):
    return (qualified, rel, start_line)

  def emit(self, symbol, has_body=True):
    key = self._key(symbol.qualified_name, symbol.relative_path, symbol.start_line)
    existing = self.by_key.get(key)
    if existing is None:
      self.by_key[key] = symbol
      self.order.append(symbol)
      return
    # Body-preference merge (legacy rule): a body-bearing symbol
    # replaces a body-less twin under the same identity.
    if symbol.has_body and not existing.has_body:
      index = self.order.index(existing)
      self.order[index] = symbol
      self.by_key[key] = symbol

  def symbols(self):
    return tuple(self.order)

  def merge_prototype_pairs(self):
    """Fold body-less prototypes into their out-of-line bodies.

    An ``extern`` prototype (e.g. ``extern function int f(...);``)
    and its later definition (``function int f(...) ... endfunction``)
    share a qualified name but different start lines, so the
    start-line-keyed merge above keeps both rows. The pairing rule
    (C++ parity): a body exists ⇒ one row (the body); no body ⇒ the
    prototype row stands alone (DPI imports have no body at all).
    """
    bodies = {}
    for symbol in self.order:
      if symbol.has_body and symbol.kind in ("function", "task", "method"):
        bodies.setdefault(symbol.qualified_name, symbol)
    if not bodies:
      return
    keep = []
    for symbol in self.order:
      if (not symbol.has_body and symbol.kind in ("function", "task", "method") and
          symbol.qualified_name in bodies):
        body = bodies[symbol.qualified_name]
        del self.by_key[self._key(symbol.qualified_name, symbol.relative_path,
                                  symbol.start_line)]
        # Body inherits the prototype's parentage when it has none.
        if body.parent_symbol_id is None and symbol.parent_symbol_id is not None:
          merged = ExtractedSymbol(
              symbol_id=body.symbol_id,
              kind=body.kind,
              qualified_name=body.qualified_name,
              signature=body.signature,
              relative_path=body.relative_path,
              start_line=body.start_line,
              end_line=body.end_line,
              ast_hash=body.ast_hash,
              docstring=body.docstring,
              leading_comments=body.leading_comments,
              parent_symbol_id=symbol.parent_symbol_id,
              calls=body.calls,
              dynamic_calls=body.dynamic_calls,
              keywords=body.keywords,
              has_body=body.has_body,
          )
          index = self.order.index(body)
          self.order[index] = merged
          self.by_key[self._key(body.qualified_name, body.relative_path,
                                body.start_line)] = merged
          bodies[symbol.qualified_name] = merged
        continue
      keep.append(symbol)
    self.order = keep


def _collect_elaborated(comp, sm, files_rel, heartbeat, comment_index=None, texts=None):
  """Elaborated emission walk; returns (symbols, events, imports).

  Walks the elaborated AST from three root families (packages minus
  ``std``, definition instance bodies, compilation units) emitting
  one ExtractedSymbol per source declaration, and records resolved
  call expressions keyed by ``id()`` for later attachment (see
  ``_attach_calls``). Subroutine *declarations* are skipped here on
  purpose: their bodies are visited for calls only, and the
  emission/ownership of subroutines is handled by the dedicated
  branch below.
  """
  from pyslang.ast import VisitAction

  emitter = _Emitter()
  calls_by_target = {}
  events = []
  imports_by_file = {}

  def target_path(sub):
    return _target_qualified(sub)

  def visit_scope(scope, cb):
    try:
      scope.visit(cb)
    except Exception:
      pass

  def handle_call(expr):
    # Record a resolved call for attachment. Stubs (unresolved
    # targets) and non-source expressions are dropped here: they get
    # their spelling edges from the CST supplement passes instead.
    sub = getattr(expr, "subroutine", None)
    if _is_stub_target(sub):
      return
    declared = target_path(sub)
    if not declared:
      return
    try:
      sm.getFileName(expr.sourceRange.start)
    except Exception:
      return
    calls_by_target.setdefault(id(expr), (declared, sub))

  def emit_symbol(sym, kind, parent_id, has_body=True):
    # One symbol per source declaration: the syntax range anchors
    # identity (file + start line) and drives ast_hash/comments. A
    # symbol without syntax (elaboration-only artifact) is skipped —
    # it has no source anchor to key on.
    syn = getattr(sym, "syntax", None)
    if syn is None:
      return
    try:
      rng = syn.sourceRange
      rel = sm.getFileName(rng.start)
      start_line = sm.getLineNumber(rng.start)
      end_line = sm.getLineNumber(rng.end)
      text = _span_text(sm, rng)
    except Exception:
      return
    qualified = _lexical_join(_scope_parts(sym)) or sym.name
    emitter.emit(
        ExtractedSymbol(
            symbol_id=f"|{qualified}",
            kind=kind,
            qualified_name=qualified,
            signature=_signature_of(text),
            relative_path=rel,
            start_line=start_line,
            end_line=end_line,
            ast_hash=_cst_hash(syn),
            docstring="",
            leading_comments=_leading_comments(sm, syn, rel, start_line - 1,
                                               comment_index or {}),
            parent_symbol_id=parent_id,
            calls=(),
            dynamic_calls=(),
            keywords=(),
            has_body=has_body,
        ))

  def cb(sym):
    k = _kind_suffix(getattr(sym, "kind", ""))
    if k == "Instance":
      # Skip descent: nested instances' bodies belong to their
      # definitions, which are walked as their own top-level bodies.
      return VisitAction.Skip
    if type(sym).__name__ == "CallExpression":
      handle_call(sym)
      return None
    syn = getattr(sym, "syntax", None)
    if syn is None or not getattr(sym, "name", ""):
      return None
    if k in _CLASS_KINDS:
      emit_symbol(sym, "class", None)
    elif k in _INTERFACE_KINDS:
      emit_symbol(sym, "interface", None)
    elif k in _PACKAGE_KINDS:
      emit_symbol(sym, "package", None)
    elif k == "Definition":
      # DefinitionSymbol: syntax is the declaration itself.
      mod_kind = _definition_kind(sym)
      emit_symbol(sym, mod_kind, None)
    elif k == "Subroutine":
      # Subroutines are emitted by the CST pass (correct lexical
      # scopes); elaboration supplies call resolution + container
      # spans. Macro-generated bodies elaborate to placeholder nets,
      # which the elaborated walk correctly ignores.
      return None
    return None

  def _definition_kind(sym):
    syn = getattr(sym, "syntax", None)
    syn_name = type(syn).__name__
    if syn_name == "InterfaceDeclarationSyntax":
      return "interface"
    if syn_name == "ProgramDeclarationSyntax":
      return "class"
    # Slang shares one ModuleDeclarationSyntax for module / interface
    # / program; the header's kind discriminates (retarget fix —
    # interfaces/programs were emitted as "module" before this).
    header = getattr(syn, "header", None) if syn is not None else None
    header_kind = str(getattr(header, "kind", "") if header is not None else "")
    if "Interface" in header_kind:
      return "interface"
    if "Program" in header_kind:
      return "class"
    if syn_name == "CheckerDeclarationSyntax":
      return "class"
    return "module"

  def _emit_subroutine(sym):
    syn = getattr(sym, "syntax", None)
    if syn is not None and _is_typedef_fn(syn):
      return
    parts = _scope_parts(sym)
    parent_class = None
    if parts and _is_class_scope(sym):
      # lexicalPath is the full path incl. name; class is second-last.
      parent_class = parts[-2] if len(parts) >= 2 else None
    kind = "method" if parent_class else "function"
    parent_id = f"|{parent_class}" if parent_class else None
    emit_symbol(sym, kind, parent_id, has_body=_sub_has_body(sym))

  def _is_class_scope(sym):
    # Elaborated SubroutineSymbol carries its declaring scope kind via
    # the parent chain; a cheap proxy: '::' depth with a ClassType
    # ancestor. Walk parentScope kinds.
    scope = getattr(sym, "parentScope", None)
    seen = 0
    while scope is not None and seen < 8:
      if _kind_suffix(getattr(scope, "kind", "")) in _CLASS_KINDS:
        return True
      scope = getattr(scope, "parentScope", None)
      seen += 1
    return False

  def _sub_has_body(sym):
    syn = getattr(sym, "syntax", None)
    if syn is None:
      return False
    return _cst_has_body(syn)

  # Roots: packages, definition instances (by body), compilation units.
  for pkg in comp.getPackages():
    if pkg.name == "std":
      continue
    cb(pkg)
    visit_scope(pkg, cb)
  for definition in comp.getDefinitions():
    cb(definition)
  for inst in comp.getRoot().topInstances:
    body = getattr(inst, "body", None)
    if body is None:
      continue
    visit_scope(body, cb)
  for cu in comp.getCompilationUnits():
    visit_scope(cu, cb)

  return emitter, calls_by_target, events, imports_by_file


def _cst_scope_parts(node, sm):
  """Lexical scope parts for a CST node, from its ``parent`` chain.

  Container declarations (module/interface/package/class/program/
  checker/config) contribute their names; the node's own name is
  excluded (callers append it). ``in_class`` is True when any
  ancestor is a class declaration.
  """
  parts = []
  in_class = False
  parent = getattr(node, "parent", None)
  guard = 0
  while parent is not None and guard < 64:
    guard += 1
    tname = type(parent).__name__
    if tname == "ClassDeclarationSyntax":
      in_class = True
      nm = _decl_name_cst(parent, sm)
      if nm:
        parts.append(nm)
    elif tname in ("ModuleDeclarationSyntax", "InterfaceDeclarationSyntax",
                   "PackageDeclarationSyntax", "ProgramDeclarationSyntax",
                   "CheckerDeclarationSyntax", "ConfigDeclarationSyntax"):
      nm = _decl_name_cst(parent, sm)
      if nm:
        parts.append(nm)
    parent = getattr(parent, "parent", None)
  parts.reverse()
  return parts, in_class


def _collect_syntax(trees, texts, sm, comment_index=None):
  """Syntax-only CST walk (Q3 fallback + macro-pass supplement).

  Emits declarations the elaborated walk cannot see (macro-generated
  bodies that elaborate to placeholder nets) and covers files whose
  elaboration produced nothing. Duplicate identities merge via the
  shared emitter's body-preference rule. The walk uses ``visit``
  (covers macro-expansion children that ``members`` misses) with
  scope derived from the ``parent`` chain.
  """
  emitter = _Emitter()

  # Typedef-callback suppression: slang flattens
  # ``typedef function ... cb_t(int);`` into a sibling
  # FunctionDeclarationSyntax (its parent is NOT the
  # TypedefDeclaration; the typedef's own name token slices empty,
  # a slang CST quirk). Suppress positionally: a fn whose span lies
  # inside a TypedefDeclaration's span in the same buffer is the
  # callback type, never a declaration.
  typedef_spans = []

  def collect_typedefs(node):
    if type(node).__name__ == "TypedefDeclarationSyntax":
      try:
        rng = node.sourceRange
        typedef_spans.append(
            (sm.getFileName(rng.start), rng.start.offset, rng.end.offset))
      except Exception:
        pass
    return None

  for tree in trees:
    try:
      tree.root.visit(collect_typedefs)
    except Exception:
      pass

  def cb(node):
    tname = type(node).__name__
    kind = _CST_KINDS.get(tname)
    if kind is None or _is_typedef_fn(node):
      return None
    scope, in_class = _cst_scope_parts(node, sm)
    if kind == "PROTO":
      kind = _proto_kind(node, sm)
      if not kind:
        return None
    if kind == "function" and _inside_typedef(node, sm, typedef_spans):
      return None
    _emit_cst(node, kind, scope, in_class, emitter, sm, texts, comment_index)
    return None

  for tree in trees:
    try:
      tree.root.visit(cb)
    except Exception:
      continue

  return emitter


def _inside_typedef(node, sm, typedef_spans):
  """Whether a node's span lies inside a typedef span (same buffer)."""
  if not typedef_spans:
    return False
  try:
    rng = node.sourceRange
    rel = sm.getFileName(rng.start)
    start = rng.start.offset
  except Exception:
    return False
  for td_rel, td_start, td_end in typedef_spans:
    # Start-containment: slang's flattened callback fn may extend
    # past the typedef's ``;`` (phantom endfunction search), but a
    # real declaration never *starts* inside a typedef statement.
    if td_rel == rel and td_start <= start <= td_end:
      return True
  return False


def _emit_cst(node, kind, scope, in_class, emitter, sm, texts, comment_index=None):
  """Emit one CST declaration as an ExtractedSymbol via the emitter.

  Scoping rules: an out-of-class definition spelled ``C::ef`` keeps
  the scoped name and points ``parent_id`` at the class; an in-class
  subroutine becomes a ``method`` owned by the last scope segment.
  Prototypes report ``has_body=False``.
  """
  try:
    rng = node.sourceRange
    rel = sm.getFileName(rng.start)
    start_line = sm.getLineNumber(rng.start)
    end_line = sm.getLineNumber(rng.end)
    text = _span_text(sm, rng)
  except Exception:
    return
  name = _decl_name_cst(node, sm)
  if not name:
    return
  is_proto = type(node).__name__ in _PROTO_WRAPPERS
  is_sub = kind in ("function", "task")
  out_kind = kind
  parent_id = None
  if is_sub and "::" in name and not scope:
    # Out-of-class definition spelled ``C::ef``: the class is the
    # leading segment of the scoped name (legacy rule).
    head, _, tail = name.partition("::")
    qualified = name
    out_kind = "method"
    parent_id = f"|{head}"
    name = tail
  else:
    qualified = _lexical_join(list(scope) + [name])
    if is_sub and in_class and scope:
      out_kind = "method"
      parent_id = f"|{scope[-1]}"
  emitter.emit(
      ExtractedSymbol(
          symbol_id=f"|{qualified}",
          kind=out_kind,
          qualified_name=qualified,
          signature=_signature_of(text),
          relative_path=rel,
          start_line=start_line,
          end_line=end_line,
          ast_hash=_cst_hash(node),
          docstring="",
          leading_comments=_leading_comments(sm, node, rel, start_line - 1,
                                             comment_index or {}),
          parent_symbol_id=parent_id,
          calls=(),
          dynamic_calls=(),
          keywords=(),
          has_body=False if is_proto else (_cst_has_body(node) if is_sub else True),
      ))


def _instance_def_qualified(inst):
  """Qualified definition name for an elaborated InstanceSymbol."""
  definition = getattr(inst, "definition", None)
  if definition is None:
    return ""
  try:
    if not (getattr(definition, "name", "") or ""):
      return ""
    return _lexical_join(_scope_parts(definition))
  except Exception:
    return ""


def _collect_instance_edge(inst, sm, symbols, collected):
  """Append an instantiation edge for `inst` to its owner's bucket.

  Resolved instances (known definitions) emit
  ``receiver=<instance name>, callee_name=<leaf>, call_kind="plain"``
  with the definition's qualified name as both ``resolved_target``
  and ``declared_path``. Unknown types (``vendor_ip`` under
  ``IgnoreUnknownModules``) never elaborate to instances; they are
  covered by the CST spelling pass instead. Ownership is the nearest
  enclosing emitted symbol (same rule as call edges).
  """
  # Skip the package-root self-instance: a definition living directly
  # inside its package visits as its own instance (``pleaf`` inside
  # ``p``); owning an edge to itself would self-loop in the graph.
  # ``declaringDefinition`` is None for these, so compare the
  # instance's own name against its definition's leaf name.
  try:
    definition = getattr(inst, "definition", None)
    if definition is not None:
      def_name = getattr(definition, "name", "") or ""
      if def_name and (getattr(inst, "name", "") or "") == def_name:
        return
    loc = getattr(inst, "location", None)
    rel = sm.getFileName(loc)
    line = sm.getLineNumber(loc)
  except Exception:
    return
  if not rel:
    return
  cands = [
      s for s in symbols
      if s.relative_path == rel and s.start_line <= line <= s.end_line
  ]
  if not cands:
    return
  owner = min(cands, key=lambda s: (s.end_line - s.start_line))
  qualified = _instance_def_qualified(inst)
  receiver = getattr(inst, "name", "") or ""
  if qualified:
    callee = qualified.rsplit("::", 1)[-1]
    edge = CallEdge(
        receiver=receiver,
        callee_name=callee,
        call_kind="plain",
        resolved_target=qualified,
        declared_path=qualified,
    )
  else:
    # Unknown definition: keep the source spelling as the callee.
    spelling = _instance_spelling(inst, sm)
    if not spelling:
      return
    callee = spelling.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
    edge = CallEdge(
        receiver=receiver,
        callee_name=callee,
        call_kind="plain",
        resolved_target="",
        declared_path=spelling,
    )
  key = (owner.qualified_name, owner.relative_path, owner.start_line)
  collected.setdefault(key, []).append(edge)


def _nearest_owner(symbols, rel, line):
  """Nearest enclosing emitted symbol owning a location, or None.

  Shared ownership rule (elaborated call pass, CST call/instance
  passes): among the symbols whose file matches and whose span
  contains the line, the smallest span wins (an inner function beats
  its enclosing module); a tie reduces to the first candidate.
  """
  cands = [
      s for s in symbols
      if s.relative_path == rel and s.start_line <= line <= s.end_line
  ]
  if not cands:
    return None
  return min(cands, key=lambda s: (s.end_line - s.start_line))


def _collect_cst_instance_edges(trees, sm, symbols, collected):
  """CST spelling edges for instantiations elaboration cannot see.

  Package-nested definitions (``p::pleaf``) and unknown modules
  (``vendor_ip``) never elaborate to ``InstanceSymbol`` under
  ``IgnoreUnknownModules``; their ``HierarchyInstantiationSyntax``
  still carries the type spelling and instance names. Emits one
  spelling edge per instance name (deduplicated against elaborated
  edges), owned by the nearest enclosing emitted symbol. A scoped
  spelling resolves through the graph when the target exists
  (``p::pleaf``), otherwise it dangles harmlessly.
  """
  by_key_seen = {(e.receiver, e.callee_name, e.call_kind)
                 for edges in collected.values()
                 for e in edges}

  def owner_for(rel, line):
    return _nearest_owner(symbols, rel, line)

  def cb(node):
    if type(node).__name__ != "HierarchyInstantiationSyntax":
      return None
    try:
      type_node = getattr(node, "type", None)
      spelling = ""
      if type_node is not None:
        if hasattr(type_node, "rawText"):
          spelling = (getattr(type_node, "rawText", "") or "").strip()
        if not spelling:
          spelling = _decl_name_cst(type_node, sm)
      if not spelling:
        return None
      callee = spelling.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
      rng = node.sourceRange
      rel = sm.getFileName(rng.start)
      line = sm.getLineNumber(rng.start)
    except Exception:
      return None
    owner = owner_for(rel, line)
    if owner is None:
      return None
    key_owner = (owner.qualified_name, owner.relative_path, owner.start_line)
    for item in getattr(node, "instances", None) or ():
      # The list also carries ``HierarchyInstantiationSyntax`` itself
      # (slang nests the instantiation as the first element); only the
      # per-instance children carry a name + connection list.
      if type(item).__name__ != "HierarchicalInstanceSyntax":
        continue
      decl = getattr(item, "decl", None)
      receiver = _decl_name_cst(decl, sm) if decl is not None else ""
      if not receiver:
        receiver = _name_text(getattr(decl, "name", None), sm)
      if not receiver:
        continue
      dedupe = (receiver, callee, "plain")
      if dedupe in by_key_seen:
        continue
      by_key_seen.add(dedupe)
      collected.setdefault(key_owner, []).append(
          CallEdge(
              receiver=receiver,
              callee_name=callee,
              call_kind="plain",
              resolved_target="",
              declared_path=spelling,
          ))
    return None

  for tree in trees:
    try:
      tree.root.visit(cb)
    except Exception:
      pass


def _cst_call_spelling(left, sm):
  """Callee spelling from an invocation's ``left`` expression, or "".

  Handles the shapes a source-level call site can carry:
  ``f()`` (identifier), ``p::f()`` (scoped), ``C::f()`` (scoped),
  ``a.b()`` (dotted attribute; slang models ``.`` with the same
  ScopedNameSyntax separator token), ``$display()`` (system task,
  rejected — never a registered symbol).
  """
  if left is None:
    return ""
  tn = type(left).__name__
  if tn == "SystemNameSyntax":
    return ""
  if tn == "ScopedNameSyntax":
    l_txt = _name_text(getattr(left, "left", None), sm)
    r_txt = _name_text(getattr(left, "right", None), sm)
    sep = str(getattr(left, "separator", "") or "")
    joiner = "::" if "::" in sep else "."
    return f"{l_txt}{joiner}{r_txt}" if r_txt else l_txt
  return _name_text(left, sm)


def _collect_cst_call_edges(trees, sm, symbols, collected):
  """CST spelling edges for calls elaboration cannot attach.

  When a module is instantiated elsewhere in the session, slang
  elaborates its subroutine bodies inside the instance hierarchy;
  they become unreachable from the elaborated walk's roots and the
  module's intra-module function calls lose their edges. The CST
  CST still carries every ``InvocationExpressionSyntax`` site: emit a
  spelling edge (``resolved_target=""``) owned by the nearest
  enclosing emitted symbol; the graph resolves it through the same
  plain-branch name lookup as any other bare call. When elaboration
  already bound the same callee leaf from the same owner (a resolved
  plain edge), the spelling twin is redundant and suppressed.
  """

  def owner_for(rel, line):
    return _nearest_owner(symbols, rel, line)

  # Dedupe keys carry the owner identity, so one `seen` set serves
  # every tree (the instance pass can't do this: its edges are
  # per-definition unique, hence its global (receiver, callee) keys).
  seen = set()
  # Callee leaves elaboration already RESOLVED per owner (any kind):
  # resolved evidence for a leaf means the spelling twin adds nothing,
  # while leaves inside unreachable bodies have no resolved edge and
  # keep their spelling. Elaboration scope-qualifies receivers
  # (``b``) versus the source spelling (``""``), so identity matching
  # on the receiver cannot work — the leaf is the stable key.
  covered = {}

  def _note_resolved(key, edges):
    covered.setdefault(key, set()).update(
        e.resolved_target.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
        for e in edges
        if e.resolved_target)

  for sym in symbols:
    key = (sym.qualified_name, sym.relative_path, sym.start_line)
    _note_resolved(key, getattr(sym, "calls", ()))
  # Records are immutable pre-rebuild; the walk's fresh edges live in
  # `collected` until the caller rebuilds them onto the symbols.
  for key, edges in collected.items():
    _note_resolved(key, edges)
  for tree in trees:
    try:
      root = tree.root
    except Exception:
      continue

    def cb(node):
      if type(node).__name__ != "InvocationExpressionSyntax":
        return None
      try:
        rng = node.sourceRange
        rel = sm.getFileName(rng.start)
        line = sm.getLineNumber(rng.start)
      except Exception:
        return None
      left = getattr(node, "left", None)
      spelling = _cst_call_spelling(left, sm)
      if not spelling:
        return None
      # Scoped spellings split at the CST node: the left operand is
      # the receiver verbatim (``pkg`` / ``a.b``), the right the leaf
      # callee — no separator string surgery to get wrong.
      if type(left).__name__ == "ScopedNameSyntax":
        receiver = _name_text(getattr(left, "left", None), sm)
        callee = _name_text(getattr(left, "right", None), sm) or spelling
      else:
        receiver = ""
        callee = spelling
      owner = owner_for(rel, line)
      if owner is None:
        return None
      key = (owner.qualified_name, owner.relative_path, owner.start_line)
      if callee in covered.get(key, ()):
        # Elaboration already resolved this callee leaf from this
        # owner; the spelling twin would add nothing.
        return None
      # Dedupe per owner (two modules in one file may legitimately
      # call the same name) and against elaboration-attached shapes.
      dedupe = (key, receiver, callee, spelling)
      if dedupe in seen:
        return None
      if any((e.receiver, e.callee_name, e.call_kind) == (receiver, callee, "plain")
             for e in collected.get(key, ())):
        # Elaboration already attached this exact edge shape.
        return None
      seen.add(dedupe)
      collected.setdefault(key, []).append(
          CallEdge(
              receiver=receiver,
              callee_name=callee,
              call_kind="plain",
              resolved_target="",
              declared_path=spelling,
          ))
      return None

    try:
      root.visit(cb)
    except Exception:
      pass


def _instance_spelling(inst, sm):
  """Source spelling of an unknown instance's type (CST fallback)."""
  syn = getattr(inst, "syntax", None)
  parent = getattr(syn, "parent", None) if syn is not None else None
  if parent is not None and type(parent).__name__ == "HierarchyInstantiationSyntax":
    type_node = getattr(parent, "type", None)
    if type_node is not None:
      if hasattr(type_node, "rawText"):
        raw = getattr(type_node, "rawText", "") or ""
        if raw.strip():
          return raw.strip()
      text = _decl_name_cst(type_node, sm)
      if text:
        return text
  return ""


def _attach_calls(emitter, comp, sm, trees=()):
  """Walk elaborated bodies once more, attaching CallExpressions.

  Ownership mirrors the legacy collector: the nearest enclosing
  emitted symbol owns the edge. Edges are collected per owner
  identity and applied by rebuilding the emitter's ordered symbols
  with augmented ``calls`` (records stay immutable).
  """
  from pyslang.ast import VisitAction

  symbols = list(emitter.symbols())

  def owner_for(rel, line):
    return _nearest_owner(symbols, rel, line)

  # Edges accumulate per owner identity first and are applied once at
  # the end: ExtractedSymbol records are immutable, so attachment is a
  # rebuild of the emitter's ordered symbols with augmented ``calls``.
  collected = {}

  def cb(sym):
    k = _kind_suffix(getattr(sym, "kind", ""))
    if k == "Instance" and type(sym).__name__ != "CallExpression":
      # Capture the instantiation edge (gap #3), then skip descent:
      # nested instances' bodies are their definitions' — already
      # walked as their own top-level bodies.
      _collect_instance_edge(sym, sm, symbols, collected)
      return VisitAction.Skip
    if k == "Subroutine":
      # Slang's default visit does not descend into subroutine bodies;
      # descend deliberately so call edges attach (owner resolution
      # happens by line containment below, same as process blocks).
      body = getattr(sym, "body", None)
      if body is not None:
        try:
          body.visit(cb)
        except Exception:
          pass
      return VisitAction.Skip
    if k == "ProceduralBlock":
      body = getattr(sym, "body", None)
      if body is not None:
        try:
          body.visit(cb)
        except Exception:
          pass
      return VisitAction.Skip
    if type(sym).__name__ == "CallExpression":
      sub = getattr(sym, "subroutine", None)
      if _is_stub_target(sub):
        return None
      try:
        rng = sym.sourceRange
        rel = sm.getFileName(rng.start)
        line = sm.getLineNumber(rng.start)
      except Exception:
        return None
      owner = owner_for(rel, line)
      edge = _call_edge(sym, sub, sm) if owner is not None else None
      if owner is not None and edge is not None:
        key = (owner.qualified_name, owner.relative_path, owner.start_line)
        collected.setdefault(key, []).append(edge)
    return None

  roots = []
  for pkg in comp.getPackages():
    if pkg.name != "std":
      roots.append(pkg)
  for inst in comp.getRoot().topInstances:
    body = getattr(inst, "body", None)
    if body is not None:
      roots.append(body)
  roots.extend(comp.getCompilationUnits())
  for root in roots:
    try:
      root.visit(cb)
    except Exception:
      # Tolerates a native crash mid-visit (pyslang raises from C++ on
      # some malformed bodies): whatever was visited stays collected,
      # the remainder is covered by the CST supplement passes (Q3).
      pass

  if trees:
    _collect_cst_instance_edges(trees, sm, symbols, collected)
    _collect_cst_call_edges(trees, sm, symbols, collected)

  if not collected:
    return
  rebuilt = []
  for sym in symbols:
    key = (sym.qualified_name, sym.relative_path, sym.start_line)
    extra = collected.get(key)
    if not extra:
      rebuilt.append(sym)
      continue
    rebuilt.append(
        ExtractedSymbol(
            symbol_id=sym.symbol_id,
            kind=sym.kind,
            qualified_name=sym.qualified_name,
            signature=sym.signature,
            relative_path=sym.relative_path,
            start_line=sym.start_line,
            end_line=sym.end_line,
            ast_hash=sym.ast_hash,
            docstring=sym.docstring,
            leading_comments=sym.leading_comments,
            parent_symbol_id=sym.parent_symbol_id,
            calls=tuple(sym.calls) + tuple(extra),
            dynamic_calls=sym.dynamic_calls,
            keywords=sym.keywords,
            has_body=sym.has_body,
        ))
  emitter.order = rebuilt
  emitter.by_key = {
      emitter._key(s.qualified_name, s.relative_path, s.start_line): s for s in rebuilt
  }


def _call_edge(expr, sub, sm):
  """Build a classified CallEdge from an elaborated CallExpression.

  The elaborated target's declared path drives the classification:
  the callee is its final segment, the receiver the enclosing scope
  (``pkg::f`` -> plain with receiver ``pkg``; ``u_leaf.lf`` ->
  attribute with receiver ``u_leaf``; bare ``helper`` -> plain).
  """
  declared = _target_qualified(sub)
  if not declared:
    return None
  parts = declared.split("::")
  callee = parts[-1].split(".")[-1]
  if len(parts) > 1:
    receiver = "::".join(parts[:-1])
    kind = "plain"
  elif "." in declared:
    receiver = declared.rsplit(".", 1)[0]
    kind = "attribute"
  else:
    receiver = ""
    kind = "plain"
  return CallEdge(
      receiver=receiver,
      callee_name=callee,
      call_kind=kind,
      resolved_target=declared,
      declared_path=declared,
  )


def run_slang_session(package_root, files, defines=(), include_dirs=(), heartbeat=None):
  """Run one slang session over a package; returns a ParseOutcome.

  Args:
    package_root: Absolute package root (files are read from disk).
    files: Ordered package-relative cover list (manifest order).
    defines: Raw ``+define+`` texts for the preprocessor.
    include_dirs: Filelist ``+incdir+`` dirs (package-relative).
    heartbeat: Optional ``(done, batch_files)`` progress callback.

  Returns:
    ParseOutcome with ``backend="slang-session"``. Never raises for
    elaboration problems (best-effort, Q3); import failure of pyslang
    itself propagates as a loud failure.
  """
  from pyslang import Bag, SourceManager
  from pyslang.ast import Compilation, CompilationFlags, CompilationOptions
  from pyslang.parsing import PreprocessorOptions
  from pyslang.syntax import SyntaxTree

  started = time.time()
  files = list(files or ())
  texts = {}
  for rel in files:
    full = os.path.join(package_root, *rel.split("/"))
    try:
      with open(full, encoding="utf-8", errors="replace") as handle:
        texts[rel] = handle.read()
    except OSError:
      texts[rel] = ""

  sm = SourceManager()
  for inc in include_dirs or ():
    full = os.path.join(package_root, *inc.split("/"))
    if os.path.isdir(full):
      try:
        sm.addUserDirectories(full)
      except Exception:
        # Tolerates a bad/duplicate include dir: slang raises on
        # non-existent or already-registered paths; a missing incdir
        # only degrades `include resolution (reported per spelling).
        pass
  # Root itself is always an include dir (``include "x.svh"`` at top).
  try:
    sm.addUserDirectories(package_root)
  except Exception:
    # Duplicate registration only (root was already added as an
    # incdir); safe to ignore.
    pass

  popts = PreprocessorOptions()
  popts.predefines = list(defines or ())
  bag = Bag([popts])
  trees = []
  for index, rel in enumerate(files):
    try:
      buf = sm.assignText(rel, texts[rel])
    except RuntimeError:
      # Already assigned via an `include from an earlier file; the
      # buffer exists — find it by name and reuse.
      buf = None
      for candidate in sm.getAllBuffers():
        try:
          candidate_name = sm.getRawFileName(candidate)
        except Exception:
          candidate_name = None
        if candidate_name == rel:
          buf = candidate
          break
      if buf is None:
        continue
    try:
      trees.append(SyntaxTree.fromBuffer(buf, sm, bag))
    except Exception:
      # Tolerates a tree the parser cannot build (hard lexer crash on
      # pathological input); the file stays uncovered and is reported
      # via files_covered, never a session failure (Q3 policy).
      continue
    if heartbeat is not None:
      heartbeat(index + 1, [rel])

  opts = CompilationOptions()
  opts.flags = CompilationFlags.IgnoreUnknownModules
  comp = Compilation(Bag([opts]))
  for tree in trees:
    comp.addSyntaxTree(tree)

  comment_index = _comment_index(sm, trees, texts)
  used_fallback = False
  try:
    emitter, _calls, _events, _imports = _collect_elaborated(comp, sm, files, heartbeat,
                                                             comment_index, texts)
    if not emitter.symbols():
      raise RuntimeError("elaboration yielded no symbols")
  except Exception:
    # In-process elaboration crash: fall back to the syntax-only CST
    # walk over the same trees (Q3). A hard child death is not caught
    # here — it propagates as a failure payload upstream.
    emitter = _collect_syntax(trees, texts, sm, comment_index)
    used_fallback = True

  # Macro-pass supplement: syntax walk merges any declaration the
  # elaborated walk missed (macro-generated bodies). Identity merge
  # keeps elaborated symbols authoritative (body-preference).
  if not used_fallback:
    syntax_emitter = _collect_syntax(trees, texts, sm, comment_index)
    for sym in syntax_emitter.symbols():
      emitter.emit(sym)

  # Attach after the merge so ownership sees CST-only symbols
  # (class methods, prototypes) as well as elaborated containers.
  if not used_fallback:
    try:
      _attach_calls(emitter, comp, sm, trees)
    except Exception:
      pass

  emitter.merge_prototype_pairs()
  symbols = emitter.symbols()
  events, imports_by_file = _include_records(trees, sm, files, package_root)
  files_covered = len({s.relative_path for s in symbols} | set(files))
  return ParseOutcome(
      symbols=symbols,
      resolve_events=tuple(events),
      imports_by_file=imports_by_file,
      parse_time_s=time.time() - started,
      backend=_BACKEND_LABEL,
      tus_parsed=len(trees),
      files_covered=files_covered,
  )


def _package_import_spellings(tree, sm):
  """Raw ``pkg::item`` / ``pkg::*`` spellings from one tree's CST."""
  spellings = []

  def cb(node):
    if type(node).__name__ != "PackageImportItemSyntax":
      return None
    pkg = _token_text(getattr(node, "package", None), sm)
    if not pkg:
      return None
    item = _token_text(getattr(node, "item", None), sm)
    spelling = f"{pkg}::{item}" if item else f"{pkg}::*"
    spellings.append(spelling)
    return None

  try:
    tree.root.visit(cb)
  except Exception:
    pass
  return spellings


def _token_text(tok, sm):
  """Text of a CST token (``rawText`` first, buffer slice fallback)."""
  if tok is None:
    return ""
  raw = getattr(tok, "rawText", None)
  if raw:
    return raw.strip()
  try:
    rng = tok.range
    text = _span_text(sm, rng)
    if text:
      return text.strip()
  except Exception:
    pass
  return ""


def _relativize(path, package_root=None):
  """Package-relative form of a resolved include path, or None.

  Slang reports disk-loaded buffers under their filesystem path;
  the resolve-event contract carries package-relative paths (the
  clang session emits absolute paths for its TUs, but SV events are
  gate evidence phrased against the repo). Absolute paths outside
  the root relativize with ``..`` intact — the gate treats those as
  external evidence, never as in-package files.
  """
  if not path:
    return None
  if package_root:
    try:
      rel = os.path.relpath(os.path.abspath(path), os.path.abspath(package_root))
      return rel.replace(os.sep, "/")
    except Exception:
      return path.replace(os.sep, "/")
  if os.path.isabs(path):
    return path.replace(os.sep, "/")
  return path.replace(os.sep, "/")


def _include_records(trees, sm, files, package_root=None):
  """`` `include `` records: resolve events + per-file spellings.

  Each ``IncludeMetadata`` carries the spelling (``path``) and the
  resolved buffer; the includer is the file whose tree carries the
  directive. Spellings feed ``session_import_groups`` grouping.
  """
  events = []
  imports = {}
  for rel in files:
    imports.setdefault(rel, [])
  for tree in trees:
    try:
      directives = list(tree.getIncludeDirectives())
    except Exception:
      directives = []
    # Includer = the buffer name this tree was built from.
    includer = None
    try:
      includer = sm.getFileName(tree.root.sourceRange.start)
    except Exception:
      pass
    includer = includer or (files[0] if files else "")
    # Package imports are elaborated declarations, not include
    # directives: harvest ``import pkg::*`` / ``pkg::item`` spellings
    # from the CST so the import gate sees the same raw strings the
    # structural collector emitted.
    for spelling in _package_import_spellings(tree, sm):
      imports.setdefault(includer, [])
      if spelling not in imports[includer]:
        imports[includer].append(spelling)
    for meta in directives:
      spelling = str(getattr(meta, "path", "") or "")
      if not spelling:
        continue
      imports.setdefault(includer, [])
      if spelling not in imports[includer]:
        imports[includer].append(spelling)
      resolved = None
      buf = getattr(meta, "buffer", None)
      if buf is not None:
        try:
          # Missing includes get an empty placeholder buffer (empty
          # name): only a non-empty name counts as resolved.
          name = sm.getRawFileName(buf.id)
          resolved = name or None
        except Exception:
          pass
      if resolved:
        resolved = _relativize(resolved, package_root)
      events.append(
          ResolveEvent(
              spelling=spelling,
              includer=includer,
              resolved_path=resolved,
              diagnosed=resolved is None,
          ))
  return events, imports
