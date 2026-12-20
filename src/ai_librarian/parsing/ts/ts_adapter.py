"""Language adapter for TypeScript sources (`.ts`, `.tsx`, `.d.ts`).

Subclasses the JavaScript adapter: every extraction rule (functions,
classes, arrow bindings, imports, calls, comments, header) is
inherited unchanged — the tree-sitter-typescript grammar keeps the
same node shapes and field names for those (verified against the
0.23.2 wheel). This module adds only what TypeScript introduces:

- New declaration nodes → symbols: ``interface_declaration``,
  ``type_alias_declaration``, ``abstract_class_declaration``,
  ``enum_declaration`` (members as symbols, mirroring C++'s
  enumerator treatment in ``cpp_scan``), ``internal_module``
  (namespaces), ``ambient_declaration`` (``declare module``/global).
- Declaration sources: ``.d.ts`` files extract with
  ``has_body=False`` (the same slot C++ headers use) and their
  body-less node variants (``function_signature``,
  ``abstract_method_signature``) route through the same extractors.
- The tsx grammar for ``.tsx`` (two lazy Language holders, suffix-
  picked — one Parser cannot serve two grammars).
- Relative-specifier ladder gains TS extensions and ``.d.ts``.

Import grammar for the gate: identical root semantics to JS
(relative bodies, bare npm roots, ``node:`` builtins). The tsconfig
``paths`` alias rung lives in the gate ladder via
`include_candidates`/`resolve_file_relative` overrides reading the
package's ``tsconfig.json`` through a JSONC-tolerant reader.
"""

import json
import os
import re

from ai_librarian.parsing.base import (
    ModuleHeader,
    ParseError,
    ParseResult,
    _node_text,
)
from ai_librarian.parsing.comments import preceding_block
from ai_librarian.parsing.js.js_adapter import JsAdapter
from ai_librarian.parsing.js.shared import (
    js_module_name,
    unquote,
)
from ai_librarian.models import ExtractedSymbol

__all__ = ["TsAdapter"]


class _Grammar:
  """One lazy tree-sitter Language; keeps import cost off module load."""

  def __init__(self, loader):
    self._loader = loader
    self._loaded = None

  @property
  def value(self):
    if self._loaded is None:
      self._loaded = self._loader()
    return self._loaded


def _typescript_language():
  import tree_sitter_typescript
  return tree_sitter_typescript.language_typescript()


def _tsx_language():
  import tree_sitter_typescript
  return tree_sitter_typescript.language_tsx()


_TS_LANGUAGE = _Grammar(_typescript_language)
_TSX_LANGUAGE = _Grammar(_tsx_language)

#: CJK-free tsconfig alias patterns are literal-ish; ``*`` is the only
#: wildcard TypeScript's ``paths`` supports, mapped one-to-one onto a
#: single capture group here.
_ALIAS_PATTERN_STAR = "*"


def _read_tsconfig(package_root):
  """Parse ``tsconfig.json`` at ``package_root``; JSONC-tolerant.

  TypeScript configs conventionally carry comments and trailing
  commas (plain JSON rejects both). Strategy: strip ``//`` and
  ``/* */`` comments and trailing commas, then ``json.loads``.
  ``extends`` chains are followed up to a small depth cap; the child's
  keys win. Malformed or missing → ``None`` (best-effort by design, a
  broken manifest never aborts a run).
  """
  path = os.path.join(package_root, "tsconfig.json")
  try:
    with open(path, "rb") as handle:
      text = handle.read().decode("utf-8", errors="replace")
  except OSError:
    return None

  def strip_comments(text):
    out = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
      ch = text[i]
      if in_string:
        out.append(ch)
        if ch == "\\" and i + 1 < n:
          out.append(text[i + 1])
          i += 2
          continue
        if ch == '"':
          in_string = False
        i += 1
        continue
      if ch == '"':
        in_string = True
        out.append(ch)
        i += 1
        continue
      if ch == "/" and i + 1 < n and text[i + 1] == "/":
        while i < n and text[i] != "\n":
          i += 1
        continue
      if ch == "/" and i + 1 < n and text[i + 1] == "*":
        i += 2
        while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
          i += 1
        i += 2
        continue
      out.append(ch)
      i += 1
    return "".join(out)

  stripped = re.sub(r",(\s*[}\]])", r"\1", strip_comments(text))
  try:
    data = json.loads(stripped)
  except ValueError:
    return None
  if not isinstance(data, dict):
    return None

  compiler = data.get("compilerOptions")
  if not isinstance(compiler, dict):
    return None

  # ``extends``: follow one level of relative-path inheritance (depth
  # capped; cycles impossible at depth 1 here, deeper chains resolved
  # recursively with the cap).
  extends = data.get("extends")
  if isinstance(extends, str) and extends:
    merged = dict(_read_tsconfig_extends(package_root, extends))
    merged.update(compiler)
    return merged
  return compiler


def _read_tsconfig_extends(package_root, spec, depth=5):
  """Resolve one ``extends`` target's ``compilerOptions`` (depth-capped)."""
  if depth <= 0:
    return {}
  base = spec
  if base.startswith("./") or base.startswith("../"):
    path = os.path.normpath(os.path.join(package_root, base))
  elif base.startswith("/"):
    path = base
  else:
    path = os.path.join(package_root, "node_modules", base)
  for candidate in (path, path + ".json"):
    try:
      with open(candidate, "rb") as handle:
        text = handle.read().decode("utf-8", errors="replace")
      break
    except OSError:
      continue
  else:
    return {}
  stripped = re.sub(r",(\s*[}\]])", r"\1", _strip_jsonc_comments(text))
  try:
    data = json.loads(stripped)
  except ValueError:
    return {}
  if not isinstance(data, dict):
    return {}
  compiler = data.get("compilerOptions")
  if not isinstance(compiler, dict):
    compiler = {}
  parent_extends = data.get("extends")
  if isinstance(parent_extends, str) and parent_extends:
    parent = _read_tsconfig_extends(os.path.dirname(candidate), parent_extends,
                                    depth - 1)
    merged = dict(parent)
    merged.update(compiler)
    return merged
  return compiler


def _strip_jsonc_comments(text):
  """Comment stripper shared by the two tsconfig readers."""
  # Same state machine as `_read_tsconfig`'s inline copy; factored for
  # the extends reader which receives raw file text.
  out = []
  i = 0
  n = len(text)
  in_string = False
  while i < n:
    ch = text[i]
    if in_string:
      out.append(ch)
      if ch == "\\" and i + 1 < n:
        out.append(text[i + 1])
        i += 2
        continue
      if ch == '"':
        in_string = False
      i += 1
      continue
    if ch == '"':
      in_string = True
      out.append(ch)
      i += 1
      continue
    if ch == "/" and i + 1 < n and text[i + 1] == "/":
      while i < n and text[i] != "\n":
        i += 1
      continue
    if ch == "/" and i + 1 < n and text[i + 1] == "*":
      i += 2
      while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
        i += 1
      i += 2
      continue
    out.append(ch)
    i += 1
  return "".join(out)


def _alias_candidates(spec, table):
  """File-relative candidate spellings for one tsconfig alias hit.

  ``@lib/x`` with ``paths: {"@lib/*": ["src/lib/*"]}`` → candidates
  for ``src/lib/x`` under the same extension ladder relative imports
  use. Returns an empty tuple when the specifier matches no pattern.
  """
  candidates = []
  if table is None:
    return ()
  paths, base_url = table
  for pattern, targets in paths.items():
    if not isinstance(targets, list):
      continue
    star = pattern.find(_ALIAS_PATTERN_STAR)
    if star >= 0:
      prefix = pattern[:star]
      suffix = pattern[star + 1:]
      if not (spec.startswith(prefix) and spec.endswith(suffix)):
        continue
      captured = spec[len(prefix):len(spec) - len(suffix) if suffix else None]
    else:
      if spec != pattern:
        continue
      captured = ""
    for target in targets:
      if not isinstance(target, str):
        continue
      body = target.replace(_ALIAS_PATTERN_STAR, captured)
      # ``baseUrl`` prefixes relative targets; the result is a
      # package-root relative POSIX path (candidates in this contract
      # are package-root relative — no ``./`` spellings).
      if base_url and not body.startswith("/"):
        body = f"{base_url}/{body}"
      body = body.lstrip("/")
      candidates.append(body.lstrip("./"))
  return tuple(candidates)


def _with_suffix_ladder(body, suffixes):
  """One package-root relative body → its TS resolution spellings.

  Same table the relative ladder walks: the literal body, explicit
  extensions, and ``index.*`` directory forms. Alias targets resolve
  to *files*, so the gate's existence probe needs the extensioned
  spellings, not the bare module path.
  """
  return tuple(body + suffix for suffix in suffixes)


class TsAdapter(JsAdapter):
  """tree-sitter-typescript extractor; see module docstring for semantics."""

  LANGUAGE_NAME = "ts"
  #: File extensions this adapter claims. ``.d.ts`` is matched by
  #: suffix before the generic ``.ts`` extension; ``.tsx`` gates on
  #: the tsx grammar (same engine, different language blob).
  EXTENSIONS = (".ts", ".tsx", ".mts", ".cts")
  #: Same group as JS: TS imports are JS ecosystem imports (one lane,
  #: one npm allowlist — the lane keys the ecosystem, not the grammar).
  IMPORT_GROUPS = ("javascript",)
  MANIFEST_KINDS = ("package_json", "tsconfig_json")
  BUILTIN_ROOTS = JsAdapter.BUILTIN_ROOTS
  WORKER_KIND = None

  #: Extension strip table for module-name minting; ``.d.ts`` is
  #: probed before ``.ts`` so ``main.d.ts`` keeps no double suffix.
  MODULE_EXTENSIONS = (".d.ts", ".ts", ".tsx", ".mts", ".cts")
  #: Relative-specifier suffix ladder, in Node/TS resolution order:
  #: the literal spelling, explicit extensions, then ``index.*`` in
  #: the directory. TS's table (not JS's) — ``.d.ts`` after the
  #: implementation extensions, matching TS's own preference.
  RELATIVE_SUFFIXES = ("", ".ts", ".tsx", ".d.ts", ".mts", ".cts", "/index.ts",
                       "/index.tsx", "/index.d.ts")

  def __init__(self, package_root, parse_ctx=None):
    super().__init__(package_root, parse_ctx)
    self._tsconfig = None

  def module_prefix(self, file_path):
    """TS module prefix: the JS `/`-path convention, TS extensions.

    Same minting rule as JS (extension stripped, ``index`` collapsed
    to its directory) walked with the TS extension table, so
    ``src/lib/util.ts`` prefixes ``lib/util`` — not ``lib/util.ts``.
    """
    return js_module_name(file_path, self.MODULE_EXTENSIONS)

  # -- grammar pick ----------------------------------------------------

  def _language_for(self, file_path):
    """tsx grammar for ``.tsx``; plain typescript for everything else."""
    if file_path.endswith(".tsx"):
      return _TSX_LANGUAGE.value
    return _TS_LANGUAGE.value

  def _parse_one(self, file_path, content):
    """Structural walk of one file — JS walk with a suffix-picked grammar.

    Mirrors ``JsAdapter._parse_one`` exactly (same top-level filter and
    header collection) with one change: the Parser is built from the
    per-suffix Language (``.tsx`` → tsx grammar, else typescript).
    """
    from tree_sitter import Language, Parser

    parser = Parser(Language(self._language_for(file_path)))
    source_bytes = content.encode("utf-8")
    try:
      tree = parser.parse(source_bytes)
    except Exception as exc:
      raise ParseError(f"The tree-sitter parser failed on {file_path}: {exc}") from exc

    root = tree.root_node
    comments = self._comment_index(root, source_bytes)
    symbols = []
    module_prefix = self.module_prefix(file_path)
    for node in root.named_children:
      if node.type == "export_statement":
        inner = node.named_children[0] if node.named_children else None
        if inner is None:
          continue
      elif node.type in (
          "function_declaration",
          "class_declaration",
          "lexical_declaration",
          "variable_declaration",
          "expression_statement",
          # TS additions to the top-level filter:
          "interface_declaration",
          "type_alias_declaration",
          "abstract_class_declaration",
          "enum_declaration",
          "internal_module",
          "ambient_declaration",
          "function_signature"):
        inner = node
      else:
        continue
      symbols.extend(
          self._extract_node(inner, source_bytes, file_path, module_prefix, comments))
    header = self._collect_header(root, source_bytes)
    return ParseResult(
        symbols=symbols + header.symbols,
        module_imports=self._extract_imports(root, source_bytes),
        module_header=ModuleHeader(
            import_lines=header.import_lines,
            bindings=header.bindings,
            constants=header.constants,
        ),
    )

  # -- declaration extraction ------------------------------------------

  def _extract_node(self, node, source, file_path, module_prefix, comments):
    """JS dispatch plus TS-only declaration node types.

    ``export_statement`` is unwrapped here (not only in ``_parse_one``)
    because TS nests declarations one level deeper than JS: namespace
    bodies and ambient blocks wrap their members in export statements,
    and the recursive namespace walk lands here.
    """
    if node.type == "export_statement":
      inner = node.named_children[0] if node.named_children else None
      if inner is None:
        return []
      return self._extract_node(inner, source, file_path, module_prefix, comments)
    if node.type == "interface_declaration":
      return [self._extract_interface(node, source, file_path, module_prefix, comments)]
    if node.type == "type_alias_declaration":
      return [
          self._extract_type_alias(node, source, file_path, module_prefix, comments)
      ]
    if node.type == "abstract_class_declaration":
      return self._extract_class(node,
                                 source,
                                 file_path,
                                 module_prefix=module_prefix,
                                 comments=comments)
    if node.type == "enum_declaration":
      return self._extract_enum(node, source, file_path, module_prefix, comments)
    if node.type == "internal_module":
      return self._extract_namespace(node, source, file_path, module_prefix, comments)
    if node.type == "ambient_declaration":
      return self._extract_ambient(node, source, file_path, module_prefix, comments)
    if node.type == "function_signature":
      # Overload/d.ts signature: first overload wins (later ones are
      # alternative spellings of the same symbol surface).
      return [
          self._extract_function(node,
                                 source,
                                 file_path,
                                 parent=None,
                                 module_prefix=module_prefix,
                                 comments=comments)
      ]
    return super()._extract_node(node, source, file_path, module_prefix, comments)

  def _extract_interface(self, node, source, file_path, module_prefix, comments):
    """`interface X { .. }` → one interface symbol (no body flag n/a)."""
    name = _node_text(node.child_by_field_name("name"), source).strip()
    qualified = f"{module_prefix}.{name}" if module_prefix else name
    return ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind="interface",
        qualified_name=qualified,
        signature=self._signature_of(node, name, source),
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

  def _extract_type_alias(self, node, source, file_path, module_prefix, comments):
    """`type X = ...` → one global symbol (a value-less binding)."""
    name = _node_text(node.child_by_field_name("name"), source).strip()
    qualified = f"{module_prefix}.{name}" if module_prefix else name
    return ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind="global",
        qualified_name=qualified,
        signature=f"type {name}",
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

  def _extract_enum(self, node, source, file_path, module_prefix, comments):
    """`enum X { .. }` → the enum symbol plus one member symbol each.

    Mirrors C++: ``cpp_scan._enum_constants`` emits enumerators as
    constant symbols with ``Enum::Member`` qualified names; TS members
    get ``Enum.Member`` the same way, mirroring the C++ convention.
    """
    name = _node_text(node.child_by_field_name("name"), source).strip()
    qualified = f"{module_prefix}.{name}" if module_prefix else name
    enum_symbol = ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind="global",
        qualified_name=qualified,
        signature=f"enum {name}",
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
    members = []
    body = node.child_by_field_name("body")
    if body is not None:
      for child in body.named_children:
        # Grammar shape: members are ``property_identifier`` (implicit
        # value) or ``enum_assignment`` (``name = value``); both carry
        # the member name in the ``name`` field.
        if child.type not in ("property_identifier", "enum_assignment"):
          continue
        member_node = child.child_by_field_name("name")
        if member_node is None:
          member_node = child
        member_name = _node_text(member_node, source).strip()
        member_qualified = f"{qualified}.{member_name}"
        members.append(
            ExtractedSymbol(
                symbol_id=ExtractedSymbol.make_symbol_id(
                    package_id="", qualified_name=member_qualified),
                kind="global",
                qualified_name=member_qualified,
                signature=f"{name}.{member_name}",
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
    return [enum_symbol, *members]

  def _extract_namespace(self, node, source, file_path, module_prefix, comments):
    """`namespace X { .. }` / `module X { .. }` → namespace + children."""
    name = _node_text(node.child_by_field_name("name"), source).strip()
    qualified = f"{module_prefix}.{name}" if module_prefix else name
    namespace_symbol = ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind="module",
        qualified_name=qualified,
        signature=f"namespace {name}",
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
      prefix = qualified
      for child in body.named_children:
        children.extend(self._extract_node(child, source, file_path, prefix, comments))
    return [namespace_symbol, *children]

  def _extract_ambient(self, node, source, file_path, module_prefix, comments):
    """`declare module "x" { .. }` / `declare global` → ambient symbols.

    Ambient blocks describe *other* modules' surfaces; their members
    are extracted as symbols with ``has_body=False`` (declarations,
    not definitions), exactly the C++ header convention. A
    string-literal module name is namespace-shaped with the literal
    quoted (e.g. ``declare module "left-pad"`` → module
    ``"left-pad"``); ``declare global`` mints a ``global`` namespace.
    """
    target = node.named_children[0] if node.named_children else None
    if target is None:
      return []
    if target.type == "module":
      # ``declare module "x" { .. }``: grammar wraps the string in a
      # ``module`` keyword node whose first named child is the string.
      strings = [c for c in target.named_children if c.type == "string"]
      if strings:
        name = unquote(_node_text(strings[0], source))
      else:
        name = _node_text(target.child_by_field_name("name") or target, source)
    elif target.type == "statement_block":
      # ``declare global { .. }``: no name node in the grammar; the
      # block's members augment the ambient global scope.
      name = "global"
    else:
      # ``declare const x`` / ``export declare class`` etc: dispatch
      # the inner declaration.
      return self._extract_node(target, source, file_path, module_prefix, comments)
    qualified = f"{module_prefix}.{name}" if module_prefix else name
    ambient_symbol = ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind="module",
        qualified_name=qualified,
        signature=f"declare {target.type}",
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
    return [ambient_symbol]

  # -- declaration-source (d.ts) behavior ------------------------------

  def _is_declaration_file(self, file_path):
    return file_path.endswith(".d.ts")

  def _extract_function(self,
                        node,
                        source,
                        file_path,
                        parent,
                        module_prefix="",
                        comments=()):
    """Function/class extraction with TS adjustments.

    ``abstract_class_declaration`` is a class in every downstream
    sense (the JS base keys ``kind`` on ``class_declaration`` only);
    ``.d.ts`` signatures carry ``has_body=False`` — the C++ header
    convention.
    """
    symbol = super()._extract_function(node,
                                       source,
                                       file_path,
                                       parent,
                                       module_prefix=module_prefix,
                                       comments=comments)
    if node.type == "abstract_class_declaration":
      symbol.kind = "class"
    if self._is_declaration_file(file_path):
      symbol = replace_has_body(symbol, False)
    return symbol

  def _extract_class(self, node, source, file_path, module_prefix, comments):
    """Class extraction; ``.d.ts`` classes carry signature members.

    The typescript grammar spells declaration-file class members as
    ``method_signature`` (and ``abstract_method_signature`` for
    abstract ones) instead of ``method_definition``; both are methods
    without bodies. Body-less members get ``has_body=False``, matching
    the header convention.
    """
    class_symbol = self._extract_function(node,
                                          source,
                                          file_path,
                                          parent=None,
                                          module_prefix=module_prefix,
                                          comments=comments)
    methods = []
    body = node.child_by_field_name("body")
    if body is not None:
      for child in body.named_children:
        if child.type in ("method_definition", "method_signature",
                          "abstract_method_signature"):
          methods.append(
              self._extract_method(child, class_symbol, class_symbol.qualified_name,
                                   source, file_path, comments))
    return [class_symbol, *methods]

  def _extract_method(self, node, class_symbol, class_qualified, source, file_path,
                      comments):
    symbol = super()._extract_method(node, class_symbol, class_qualified, source,
                                     file_path, comments)
    if self._is_declaration_file(file_path):
      symbol = replace_has_body(symbol, False)
    return symbol

  # -- import grammar for the gate --------------------------------------

  def include_candidates(self, raw_import, including_rel, include_dirs=()):
    """Relative ladder with TS extensions plus the tsconfig alias rung.

    Order: alias candidates first (a ``paths`` hit is the project's
    own resolution rule, resolved against the bound package's
    ``tsconfig.json``), then Node's relative ladder with TS
    extensions (literal → ``.ts .tsx .d.ts .mts .cts`` → ``index.*``),
    reusing the JS algorithm with the TS suffix table. Bare specifiers
    return nothing here — they resolve through the bare-name ladder,
    not file-relative probes.
    """
    spec = raw_import.strip()
    # Alias rung first: a ``paths`` hit is the project's own
    # resolution rule and its spellings are *bare* (``@app/lib/greet``),
    # so the alias match must precede the relative-only ladder.
    alias = _alias_candidates(spec, self._tsconfig_alias_table())
    if not spec.startswith((".", "/")):
      return tuple(
          dict.fromkeys(
              spelling for body in alias
              for spelling in _with_suffix_ladder(body, self.RELATIVE_SUFFIXES)))
    base = self._relative_ladder(spec, including_rel)
    return tuple(dict.fromkeys((*alias, *base)))

  def _tsconfig_alias_table(self):
    """(paths, base_url) from the bound package's tsconfig, or ``None``."""
    compiler = _read_tsconfig(self.package_root)
    if compiler is None:
      return None
    paths = compiler.get("paths")
    base_url = compiler.get("baseUrl")
    if not isinstance(paths, dict) or not paths:
      return None
    if base_url is not None and not isinstance(base_url, str):
      base_url = None
    return paths, base_url or ""

  def _relative_ladder(self, spec, including_rel):
    """Node's ladder walked with the TS suffix table.

    Two probe groups, in Node/TS resolution order:

    1. Extension-explicit: the literal body + each ``.d.ts .ts .tsx
       .mts .cts`` suffix (declaration files probed before
       implementations at the same stem is *not* TS's order — TS
       prefers ``.ts`` over ``.d.ts``; the table is ordered
       accordingly).
    2. Directory: the body as a directory with ``index.*`` inside.

    The specifier is joined onto the including file's directory and
    ``./``/``../`` normalized; joins escaping the package are dropped.
    """
    base_dir = including_rel.rsplit("/", 1)[0] if "/" in including_rel else ""
    segments = [part for part in base_dir.split("/") if part]
    for segment in spec.split("/"):
      if segment in ("", "."):
        continue
      if segment == "..":
        if not segments:
          return ()  # escapes the package: no honest path
        segments.pop()
        continue
      segments.append(segment)
    if not segments:
      return ()
    body = "/".join(segments)
    candidates = []
    for suffix in self.RELATIVE_SUFFIXES:
      candidates.append(body + suffix)
    return tuple(candidates)


def replace_has_body(symbol, has_body):
  """Return a copy of ``symbol`` with ``has_body`` set (records are frozen
  by convention; ``ExtractedSymbol`` exposes plain attributes so a
  targeted rebind keeps the change surgical)."""
  symbol.has_body = bool(has_body)
  return symbol
