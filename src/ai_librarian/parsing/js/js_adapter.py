"""Language adapter for JavaScript sources (ESM/CJS MVP).

Extracts module-level functions, classes, arrow functions bound to
top-level ``const``/``let``, and module-scope globals, plus imports
(ESM ``import ... from "x"`` and CJS ``require("x")``). Alias
bindings (``import x as y`` renamed imports, ``const x = require(..)``)
are recorded for call attribution exactly like the Python adapter.

The adapter also implements this language's import grammar for every
downstream stage (see ``base.LanguageAdapter`` for the hook contract):

* ``import_roots`` — the package part of a bare specifier. An
  ``@scope/pkg`` specifier is ONE root spanning two segments;
  subpaths never extend the root (``lodash/debounce`` → ``lodash``).
  Relative specifiers (``./x``) resolve file-relative like C++ quoted
  includes: their body is returned so the gate's local ladder can
  match it against parse results (``import_roots`` returning nothing
  would misclassify a relative import as KNOWN).
* ``BUILTIN_ROOTS`` — Node.js builtin module names (the authority for
  the gate's KNOWN verdict on ``node:fs`` and bare ``fs`` spellings).
* ``normalize_root`` — lowercase; npm package names are case-sensitive
  in practice but resolve case-insensitively on case-insensitive
  filesystems, and dashes/underscores are NOT folded (unlike Python)
  because npm treats them as distinct names.

Relative imports are intra-package wiring resolved by the gate's
local ladder (candidate resolution via ``include_candidates``);
self-references and workspace siblings resolve through the detected
roots (own ``package.json`` ``name`` and ``workspaces`` members) so
they land INTERNAL without ever reaching a lane.

Design note (slice 1 decision, see .chatty/scratch/js_slice1_plan.md):
no Node/tsserver delegation — snapshots have no ``node_modules``, so
full Node resolution is impossible by construction. The gate ladder +
websearch lane are the designed answer for out-of-environment
dependencies, same as Python.
"""

import glob
import json
import os

from ai_librarian.models import CallEdge, DynamicCall, ExtractedSymbol, ModuleImports
from ai_librarian.parsing.base import (
    LanguageAdapter,
    ModuleHeader,
    ParseError,
    ParseResult,
    _node_text,
)
from ai_librarian.parsing.comments import normalize_cpp_comment, preceding_block

__all__ = ["JsAdapter"]

#: Node.js builtin modules (node: scheme and bare spellings). The
#: canonical list for the current Node LTS line; builtins are curated
#: like every other ecosystem allowlist (no runtime oracle exists).
JS_BUILTIN_ROOTS = frozenset((
    "assert",
    "async_hooks",
    "buffer",
    "child_process",
    "cluster",
    "console",
    "constants",
    "crypto",
    "dgram",
    "diagnostics_channel",
    "dns",
    "domain",
    "events",
    "fs",
    "http",
    "http2",
    "https",
    "inspector",
    "module",
    "net",
    "os",
    "path",
    "perf_hooks",
    "process",
    "punycode",
    "querystring",
    "readline",
    "repl",
    "stream",
    "string_decoder",
    "sys",
    "timers",
    "tls",
    "trace_events",
    "tty",
    "url",
    "util",
    "v8",
    "vm",
    "wasi",
    "worker_threads",
    "zlib",
))

#: File extensions this adapter claims. ``.jsx`` is gated on the
#: grammar smoke test (tree-sitter-javascript parses JSX natively).
EXTENSIONS = (".js", ".mjs", ".cjs", ".jsx")

#: Relative-specifier extension variants, tried in Node's resolution
#: order (explicit extensions first, then ``index.*`` in the dir).
_RELATIVE_SUFFIXES = ("", ".js", ".mjs", ".cjs", ".jsx", "/index.js", "/index.mjs",
                      "/index.cjs")

#: Directory segments that hold no importable code for JS trees:
#: tests, docs, build output, dependency snapshots. Matched by name at
#: the import-root level only (mirrors the Python adapter's ladder).
_NON_IMPORT_ROOT_DIRS = frozenset([
    "test",
    "tests",
    "spec",
    "__tests__",
    "node_modules",
    "dist",
    "build",
    "coverage",
    "docs",
    "doc",
    "examples",
    "example",
    "scripts",
    "script",
    "benchmarks",
    "bench",
])


def _read_package_json(package_root):
  """Parse ``package.json`` at ``package_root``; tolerant of malformed.

  Returns the decoded dict, or ``None`` when the file is missing or
  not valid JSON — detection evidence is best-effort by design, and a
  broken manifest must never abort a run.
  """
  path = os.path.join(package_root, "package.json")
  try:
    with open(path, "rb") as handle:
      data = json.loads(handle.read().decode("utf-8", errors="replace"))
  except (OSError, ValueError):
    return None
  return data if isinstance(data, dict) else None


def _workspace_specs(package_root):
  """Workspace member packages: {name: rel_dir} from ``workspaces``.

  Accepts the two documented ``workspaces`` shapes (a single glob
  string or a list of glob strings). Each glob is expanded against the
  package root; a member counts only when its own ``package.json``
  declares a ``name``. Globs matching a directory with no manifest
  (e.g. ``packages/*`` before any member exists) contribute nothing.
  """
  data = _read_package_json(package_root) or {}
  raw = data.get("workspaces")
  if isinstance(raw, str):
    raw = [raw]
  if not isinstance(raw, list):
    return {}
  specs = {}
  for pattern in raw:
    if not isinstance(pattern, str) or not pattern:
      continue
    for member in sorted(glob.glob(os.path.join(package_root, pattern))):
      if not os.path.isdir(member):
        continue
      member_data = _read_package_json(member)
      if not member_data:
        continue
      name = member_data.get("name")
      if isinstance(name, str) and name:
        rel = os.path.relpath(member, package_root).replace(os.sep, "/")
        specs[name] = rel
  return specs


def _root_of_spec(spec):
  """Package root of a bare specifier (scope spans two segments).

  ``lodash`` → ``lodash``; ``lodash/debounce`` → ``lodash``;
  ``@babel/core`` → ``@babel/core``; ``@babel/core/lib/x`` →
  ``@babel/core``.
  """
  if spec.startswith("@"):
    return "/".join(spec.split("/")[:2])
  return spec.split("/")[0]


def _valid_root(name):
  """Whether ``name`` can be the first segment of an import root.

  Bare npm names start with alphanumerics; scoped names start with
  ``@`` (``@babel/core``) and are valid roots spanning two segments.
  """
  return bool(name) and (name[0].isalnum() or (name.startswith("@") and "/" in name))


class _Language:
  """Lazy tree-sitter Language loader; keeps import cost off module load."""

  def __init__(self):
    self._loaded = None

  @property
  def value(self):
    if self._loaded is None:
      import tree_sitter_javascript

      self._loaded = tree_sitter_javascript.language()
    return self._loaded


_LANGUAGE = _Language()


def _js_module_name(rel_path):
  """`/`-joined module name for one JS file path.

  Extension stripped, ``index`` collapsed to its directory (a
  directory's ``index.js`` IS the directory in Node's resolution):
  ``src/lib/index.js`` → ``src/lib``; ``util.js`` → ``util``. Raw
  path segments are kept (JS module names are `/`-paths, never
  dotted) with the ``src/`` prefix stripped to match anchor roots.
  """
  stripped = rel_path
  if stripped.startswith("src/"):
    stripped = stripped[len("src/"):]
  for ext in EXTENSIONS:
    if stripped.endswith(ext):
      stripped = stripped[:-len(ext)]
      break
  parts = [part for part in stripped.split("/") if part]
  if len(parts) > 1 and parts[-1] == "index":
    # ``index`` collapses to its *directory* (Node resolution), but a
    # top-level ``index.js`` keeps its stem: an empty module name is
    # not a stable symbol prefix.
    parts = parts[:-1]
  return "/".join(parts)


class JsAdapter(LanguageAdapter):
  """tree-sitter-javascript extractor; see module docstring for semantics."""

  LANGUAGE_NAME = "js"
  EXTENSIONS = EXTENSIONS
  #: ModuleImports group key for this language's raw import spellings.
  IMPORT_GROUPS = ("javascript",)
  MANIFEST_KINDS = ("package_json",)
  BUILTIN_ROOTS = JS_BUILTIN_ROOTS
  #: In-process structural walk (Python-style): no spawned worker, no
  #: libclang/pyslang — tree-sitter-javascript only.
  WORKER_KIND = None

  @staticmethod
  def is_builtin_import(raw_import, roots, system_dirs=None):
    """Whether one import names a Node builtin.

    ``node:``-prefixed spellings are builtins by construction; bare
    spellings match the builtin table on their package root (a local
    ``fs/`` directory resolves INTERNAL first — the ladder consults
    this hook only after the local rung fails, matching Node's own
    resolution where relative/local specifiers shadow builtins).
    """
    del system_dirs
    if raw_import.startswith("node:"):
      return True
    if raw_import.startswith((".", "/")):
      return False
    return bool(roots) and roots[0] in JsAdapter.BUILTIN_ROOTS

  @staticmethod
  def import_roots(raw_import):
    """Package root(s) of one raw specifier; empty for pure-relative.

    Bare specifiers yield their package root (``@scope/pkg`` spans two
    segments, subpaths never extend the root). Relative specifiers
    yield the body path — NOT the empty tuple: the gate consults
    ``import_roots`` after ``import_roots``-empty spellings would be
    matched against local/indexed/KNOWN with no candidates, so the
    body must be present for the local ladder (``include_candidates``)
    to resolve it against parse results, exactly like C++ quoted
    includes.
    """
    spec = raw_import.strip()
    if spec.startswith("node:"):
      return (spec[len("node:"):].split("/")[0],)
    if spec.startswith((".", "/")):
      body = _strip_relative_suffix(spec)
      if not body.rstrip("./"):
        # A self-directory spelling (``.``) names no file; the local
        # ladder resolves it via include_candidates, not import roots.
        return ()
      return (body,)
    if not _valid_root(spec):
      return ()
    # Raw import specifiers never carry npm version ranges; the name
    # is everything before the first "/" (scope-aware).
    root = _root_of_spec(spec)
    return (root,) if _valid_root(root) else ()

  @staticmethod
  def normalize_root(root):
    """Case-fold only: npm names resolve case-insensitively on disk.

    Dashes and underscores are preserved (unlike Python's ``-`` →
    ``_``): npm treats ``my-pkg`` and ``my_pkg`` as distinct names, so
    folding would merge identities that are actually separate
    packages.
    """
    return root.lower()

  @staticmethod
  def lane_key(raw_import):
    """``"js:"`` + package root so verdict keys never collide with
    same-named Python packages (the ``python:``/``cpp:``/``js:``
    verdict-key convention).
    """
    roots = JsAdapter.import_roots(raw_import)
    for root in roots:
      if root:
        return f"js:{root}"
    return f"js:{raw_import}"

  @staticmethod
  def owns_lane_key(root):
    """Whether ``root`` is a ``"js:"``-prefixed lane key (see `lane_key`)."""
    return root.startswith("js:")

  @staticmethod
  def detect_import_roots(package_root):
    """Detect this package's importable roots from its on-disk tree.

    Evidence in strength order, strongest first:

    1. *Manifest* (``"manifest"``): the own ``package.json`` ``name``
       (the self-reference root) plus each ``workspaces`` member's
       ``name`` (workspace siblings are importable by bare name).
    2. *Layout* (``"derived"``): top-level directories that are not in
       the non-import denylist — Node resolves bare specifiers only
       against the dependency closure, so layout roots exist purely to
       anchor local module naming, and a package with no manifest still
       mints stable names for script-style trees.

    Returns:
      (tuple[str, ...], str): (roots, evidence) per the base-class
      contract; ``"unknown"`` with no roots when nothing applies.
    """
    roots = []
    data = _read_package_json(package_root) or {}
    name = data.get("name")
    if isinstance(name, str) and name:
      roots.append(name)
    roots.extend(sorted(_workspace_specs(package_root)))
    if roots:
      return tuple(dict.fromkeys(roots)), "manifest"
    try:
      entries = sorted(os.listdir(package_root))
    except OSError:
      return (), "unknown"
    derived = [
        entry for entry in entries
        if os.path.isdir(os.path.join(package_root, entry)) and
        entry not in _NON_IMPORT_ROOT_DIRS and not entry.startswith(".")
    ]
    if derived:
      return tuple(derived), "derived"
    return (), "unknown"

  def local_module_names(self, rel_path, package_root):
    """Path anchors one workspace file offers as importable names.

    Node semantics: an import of a *file* is spelled as its package
    root-relative path (``./src/lib.js``), and a directory import
    resolves to its ``index.js``. The anchors are therefore the
    ``src/``-stripped, extension-stripped path (``index`` collapsed to
    its directory) — the exact shape `_js_module_name` mints — so the
    gate matches a specifier body against the file that provides it.
    """
    del package_root
    name = _js_module_name(rel_path)
    anchors = [name]
    if "/" in name:
      # The full path is importable; so is every sub-chain of it
      # (``import { x } from "../pkg"`` from a sibling resolves to the
      # sibling's dir when it has an index).
      anchors.append(name.rsplit("/", 1)[0])
    return tuple(dict.fromkeys(anchors))

  @staticmethod
  def include_candidates(raw_import, including_rel, include_dirs=()):
    """Ordered file-relative candidates for one relative specifier.

    Node's resolution ladder for relative imports, in order: the
    literal spelling, each conventional extension variant
    (``.js .mjs .cjs .jsx``), then ``index.*`` inside the directory.
    Candidates are package-root relative POSIX paths; joins escaping
    the package (``../`` past the root) are dropped, never offered.
    ``include_dirs`` is the C++ probe — accepted-and-ignored here.
    """
    del include_dirs
    spec = raw_import.strip()
    if not spec.startswith((".", "/")):
      return ()
    base_dir = (including_rel.rsplit("/", 1)[0] if "/" in including_rel else "")
    parts = [part for part in (base_dir, spec) if part]
    joined = "/".join(parts)
    # Normalize: collapse ``./`` segments and resolve ``../`` one step.
    segments = []
    for segment in joined.split("/"):
      if segment in ("", "."):
        continue
      if segment == "..":
        if not segments:
          return ()  # escapes the package: dropped, never offered
        segments.pop()
        continue
      segments.append(segment)
    if not segments:
      return ()
    resolved = "/".join(segments)
    # A spelling naming its extension explicitly (``./x.js``) probes
    # only that file (plus its directory-index forms) — Node does not
    # re-try other extensions once the specifier carries one. The
    # extension-stripped form is offered too: the gate matches
    # candidates against `local_module_names` anchors, which are
    # extension-less module paths (``lib`` for ``lib/index.js``).
    has_ext = any(resolved.endswith(ext) for ext in EXTENSIONS)
    candidates = [resolved]
    if has_ext:
      stripped = _strip_relative_suffix(resolved)
      candidates.append(stripped)
      candidates.extend(
          f"{stripped}/index{suffix}" for suffix in _RELATIVE_SUFFIXES if suffix)
    else:
      candidates.extend(
          f"{resolved}{suffix}" for suffix in _RELATIVE_SUFFIXES if suffix)
    seen = []
    for candidate in candidates:
      if candidate not in seen:
        seen.append(candidate)
    return tuple(seen)

  @staticmethod
  def resolve_file_relative(raw_import, including_rel):
    """Resolve a relative specifier against the including directory.

    Node's file-relative rule (ESM and CJS agree): the specifier is
    joined onto the including file's directory, ``./``/``../``
    segments normalized; a join escaping the package returns ``None``
    (never offered as a candidate). Existence is *not* consulted — the
    gate's local ladder owns it.
    """
    spec = raw_import.strip()
    if not spec.startswith((".", "/")):
      return None
    base_dir = including_rel.rsplit("/", 1)[0] if "/" in including_rel else ""
    segments = [part for part in base_dir.split("/") if part]
    for segment in spec.split("/"):
      if segment in ("", "."):
        continue
      if segment == "..":
        if not segments:
          return None  # escapes the package: no honest path
        segments.pop()
        continue
      segments.append(segment)
    if not segments:
      return None
    return _strip_relative_suffix("/".join(segments))

  def module_prefix(self, file_path):
    """Dotted-free module prefix: JS qualified names use ``/`` paths.

    ``src/lib/util.js`` in a package rooted at ``pkg`` prefixes
    ``lib/util`` (the detected root is the package's own name, which
    local imports never spell when file-relative). Rootless
    construction mints the bare path form.
    """
    return _js_module_name(file_path)

  def module_name_for_file(self, file_path):
    """Module name for one file; script-style trees still mint names.

    `module_prefix` never returns ``None`` for JS (raw paths are
    always mintable); the rootless convention equals the path-bound
    one because naming is package-root-relative by construction.
    """
    return self.module_prefix(file_path)

  @staticmethod
  def search_query(root, apis):
    """Websearch lane query for one used package root.

    npm-hosted packages are documented as a whole, not per-API on a
    stable reference site, so the query names the root and the joined
    APIs: ``"{root} javascript {api1} {api2} reference documentation"``.
    """
    return f"{root} javascript {' '.join(apis)} reference documentation"

  @staticmethod
  def search_api_query(root, api_name):
    """Per-API lane query shape for one used API of a root."""
    return f"{root} javascript {api_name} reference documentation"

  @staticmethod
  def session_import_groups(raw_imports):
    """Session pass group split: everything lands in ``javascript``.

    The structural walk records ESM and CJS spellings in one group;
    the session path must agree so the gate sees identical strings
    from either path (this adapter is in-process, WORKER_KIND is
    ``None``, but the hook keeps the contract explicit).
    """
    return {"javascript": list(raw_imports)}

  @staticmethod
  def interpretation(record, package):
    """Import snippet derived from the package's import roots.

    JS imports spell the *path* under the package root (never dotted
    module names), so the snippet is a file-relative import of the
    symbol's file: ``import { leaf } from "./lib/util.js"``. ``None``
    when the symbol's path sits outside the package's declared roots
    — the honest answer, since imports under other roots would not
    resolve.
    """
    del package
    coordinates = record.get("coordinates") or {}
    relative_path = coordinates.get("relative_path") or ""
    if not relative_path:
      return None
    module = _js_module_name(relative_path)
    qualified_name = record.get("qualified_name") or ""
    leaf = qualified_name.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
    if not leaf or leaf == module.rsplit("/", 1)[-1]:
      return f'import "./{module}.js"'
    return f'import {{ {leaf} }} from "./{module}.js"'

  def parse(self, files):
    """Batch parse: one independent structural walk per file.

    In-process (``WORKER_KIND is None``); file texts come from
    ``parse_ctx.texts`` when the caller pre-read them, else from disk.
    """
    texts = self.parse_ctx.texts if self.parse_ctx is not None else {}
    results = {}
    for rel in files:
      content = texts.get(rel)
      if content is None:
        full = os.path.join(self.package_root, *rel.split("/"))
        with open(full, "rb") as handle:
          content = handle.read().decode("utf-8", errors="replace")
      results[rel] = self._parse_one(rel, content)
    return results

  def _parse_one(self, file_path, content):
    """Structural walk of one file (Python-style per-file extraction)."""
    from tree_sitter import Language, Parser

    parser = Parser(Language(_LANGUAGE.value))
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
        # exported declarations are the definitions themselves (the
        # export_statement wraps a function/class/lexical declaration).
        inner = node.named_children[0] if node.named_children else None
        if inner is None:
          continue
      elif node.type in ("function_declaration", "class_declaration",
                         "lexical_declaration", "variable_declaration",
                         "expression_statement"):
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

  def _extract_node(self, node, source, file_path, module_prefix, comments):
    """Dispatch one top-level node to the right extractor; symbols out."""
    if node.type in ("function_declaration", "generator_function_declaration"):
      return [
          self._extract_function(node,
                                 source,
                                 file_path,
                                 parent=None,
                                 module_prefix=module_prefix,
                                 comments=comments)
      ]
    if node.type == "class_declaration":
      return self._extract_class(node,
                                 source,
                                 file_path,
                                 module_prefix=module_prefix,
                                 comments=comments)
    if node.type in ("lexical_declaration", "variable_declaration"):
      symbols = []
      for child in node.named_children:
        if child.type == "variable_declarator":
          symbols.extend(
              self._extract_declarator(child, source, file_path, module_prefix,
                                       comments))
      return symbols
    if node.type == "expression_statement":
      # Assignment expression (``exports.helper = ...``) is header
      # provenance, not a named definition; CJS export surfacing lives
      # in the header collector.
      return []
    return []

  def _extract_declarator(self, node, source, file_path, module_prefix, comments):
    """One ``variable_declarator``: arrow fn / class expr → symbol,
    other value → global."""
    name_node = node.child_by_field_name("name")
    value = node.child_by_field_name("value")
    if name_node is None:
      return []
    # A ``require`` result is an *import binding*, not a package-level
    # symbol: the binding table (module_imports.bindings) carries it,
    # and minting a global would double-count the dependency.
    if value is not None and value.type == "call_expression":
      callee = value.child_by_field_name("function")
      if callee is not None and _node_text(callee, source).strip() == "require":
        return []
    name = _node_text(name_node, source).strip()
    qualified = f"{module_prefix}.{name}" if module_prefix else name
    if value is not None and value.type in ("arrow_function", "function_expression",
                                            "function", "generator_function", "class"):
      return self._extract_function_like(value, name, qualified, source, file_path,
                                         node, comments)
    return self._extract_global(node, name, qualified, source, file_path, comments)

  def _extract_function_like(self, value, name, qualified, source, file_path,
                             declarator, comments):
    """Arrow/function-expression/class bound to a top-level name."""
    is_class = value.type == "class"
    signature_name = name
    params_node = value.child_by_field_name("parameters")
    parameters = (" ".join(_node_text(params_node, source).split())
                  if params_node is not None else "()")
    symbol = ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind="class" if is_class else "function",
        qualified_name=qualified,
        signature=f"{signature_name}{parameters}",
        relative_path=file_path,
        start_line=declarator.start_point[0] + 1,
        end_line=declarator.end_point[0] + 1,
        ast_hash=self.normalized_hash(declarator, source),
        docstring="",
        leading_comments=preceding_block(comments, declarator.start_point[0]),
        calls=tuple(self._collect_calls(value, source)),
        dynamic_calls=tuple(self._collect_dynamic_calls(value, source)),
        keywords=(),
    )
    if not is_class:
      return [symbol]
    # Class-expression methods: named method definitions in the body.
    methods = []
    body = value.child_by_field_name("body")
    if body is not None:
      for child in body.named_children:
        if child.type == "method_definition":
          methods.append(
              self._extract_method(child, symbol, qualified, source, file_path,
                                   comments))
    return [symbol, *methods]

  def _extract_function(self,
                        node,
                        source,
                        file_path,
                        parent,
                        module_prefix="",
                        comments=()):
    """Build one ExtractedSymbol for a function/class declaration."""
    name = _node_text(node.child_by_field_name("name"), source).strip()
    if parent is not None:
      qualified = f"{parent.qualified_name}.{name}"
    elif module_prefix:
      qualified = f"{module_prefix}.{name}"
    else:
      qualified = name
    start = node.start_point[0]
    return ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind="method" if parent else
        ("class" if node.type == "class_declaration" else "function"),
        qualified_name=qualified,
        signature=self._signature_of(node, name, source),
        relative_path=file_path,
        start_line=start + 1,
        end_line=node.end_point[0] + 1,
        ast_hash=self.normalized_hash(node, source),
        docstring="",
        leading_comments=preceding_block(comments, start),
        parent_symbol_id=parent.symbol_id if parent else None,
        calls=tuple(self._collect_calls(node, source)),
        dynamic_calls=tuple(self._collect_dynamic_calls(node, source)),
        keywords=(),
    )

  def _extract_method(self, node, class_symbol, class_qualified, source, file_path,
                      comments):
    """One class-body ``method_definition`` as a method symbol."""
    name = _node_text(node.child_by_field_name("name"), source).strip()
    qualified = f"{class_qualified}.{name}"
    return ExtractedSymbol(
        symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                 qualified_name=qualified),
        kind="method",
        qualified_name=qualified,
        signature=self._signature_of(node, name, source),
        relative_path=file_path,
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        ast_hash=self.normalized_hash(node, source),
        docstring="",
        leading_comments=preceding_block(comments, node.start_point[0]),
        parent_symbol_id=class_symbol.symbol_id,
        calls=tuple(self._collect_calls(node, source)),
        dynamic_calls=tuple(self._collect_dynamic_calls(node, source)),
        keywords=(),
    )

  def _signature_of(self, node, name, source):
    """Whitespace-normalized ``name(params)`` from a definition node."""
    params_node = node.child_by_field_name("parameters")
    if params_node is None:
      return name
    return f"{name}{' '.join(_node_text(params_node, source).split())}"

  def _extract_class(self, node, source, file_path, module_prefix, comments):
    """Class declaration symbol followed by its methods."""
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
        if child.type == "method_definition":
          methods.append(
              self._extract_method(child, class_symbol, class_symbol.qualified_name,
                                   source, file_path, comments))
    return [class_symbol, *methods]

  def _extract_global(self, node, name, qualified, source, file_path, comments):
    """Top-level non-function binding → kind "global" symbol."""
    signature = _node_text(node, source).strip()
    if len(signature) > 120:
      signature = signature[:117] + "..."
    value = node.child_by_field_name("value")
    preview = " ".join(_node_text(value, source).split()) if value else ""
    if len(preview) > 80:
      preview = preview[:77] + "..."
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
        has_body=True,
    )
    del name, preview
    return [symbol]

  def _collect_header(self, root, source):
    """Import lines + CJS export provenance for the ModuleHeader."""
    import_lines = []
    for node in root.named_children:
      if node.type in ("import_statement", "expression_statement"):
        text = _node_text(node, source).strip()
        if "require(" in text or node.type == "import_statement":
          import_lines.append(text)
    return _HeaderData(import_lines=import_lines, bindings=[], constants=[], symbols=[])

  def _extract_imports(self, module_node, source):
    """Collect import statements + require bindings for attribution.

    Raw spellings keep the specifier text verbatim (the gate re-roots
    them through `import_roots`); ESM and CJS land in the same
    ``javascript`` group. ``bindings`` maps in-file names to specifiers
    for call attribution:
      ``import { readFile } from "node:fs/promises"`` -> bindings for
        each named import (``readFile=node:fs/promises``),
      ``const _ = require("lodash")`` -> ``_=lodash``,
      ``import * as utils from "./utils.js"`` -> ``utils=./utils.js``.
    """
    imports = []
    bindings = []
    for node in module_node.named_children:
      if node.type == "import_statement":
        source_node = node.child_by_field_name("source")
        if source_node is None:
          continue
        spec = _unquote(_node_text(source_node, source))
        imports.append(spec)
        for child in node.named_children:
          if child.type == "import_clause":
            bindings.extend(self._clause_bindings(child, source, spec))
      elif node.type in ("lexical_declaration", "variable_declaration"):
        # CJS: ``const x = require("y")`` (optionally destructured).
        # The grammar wraps these in a variable_declarator, not an
        # assignment expression.
        for declarator in node.named_children:
          if declarator.type != "variable_declarator":
            continue
          spec = _require_spec(declarator, source)
          if spec is None:
            continue
          imports.append(spec)
          bound = _require_bound_name(declarator, source)
          if bound:
            bindings.append(f"{bound}={spec}")

    seen = []
    for item in imports:
      if item and item not in seen:
        seen.append(item)
    return ModuleImports.build(imports={"javascript": seen}, bindings=bindings)

  def _clause_bindings(self, clause, source, spec):
    """Bindings for one ESM import clause (default / named / namespace)."""
    bindings = []
    for child in clause.named_children:
      if child.type == "identifier":
        bindings.append(f"{_node_text(child, source).strip()}={spec}")
      elif child.type == "namespace_import":
        # Grammar shape: ``* as <identifier>`` — the identifier is an
        # unnamed child (no field name).
        for alias in child.named_children:
          if alias.type == "identifier":
            bindings.append(f"{_node_text(alias, source).strip()}={spec}")
      elif child.type == "named_imports":
        for specifier in child.named_children:
          if specifier.type != "import_specifier":
            continue
          name_node = specifier.child_by_field_name("name")
          alias_node = specifier.child_by_field_name("alias")
          local = (_node_text(alias_node, source)
                   if alias_node is not None else _node_text(name_node, source))
          bindings.append(f"{local.strip()}={spec}")
    return bindings

  def _collect_calls(self, node, source):
    """Walk the definition body recording statically resolvable calls.

    Nested function/class definitions are skipped: their calls belong
    to *their* symbols (extracted separately). ``this.method()`` is the
    JS analogue of the Python ``self`` call (resolved to the enclosing
    class); other attribute calls stay "attribute", bare calls "plain".
    """
    calls = []
    stack = [node]
    while stack:
      current = stack.pop()
      for child in current.named_children:
        if child.type in ("function_declaration", "function_expression",
                          "arrow_function", "generator_function",
                          "generator_function_declaration", "class",
                          "class_declaration"):
          continue  # nested scope: another symbol owns these calls
        if child.type == "call_expression":
          calls.append(self._classify_call(child, source))
        stack.append(child)
    return calls

  def _classify_call(self, call_node, source):
    """Map one ``call_expression`` to a CallEdge with the right kind."""
    callee = call_node.child_by_field_name("function")
    if callee is None:
      return CallEdge(callee_name="", call_kind="plain")
    callee_text = _node_text(callee, source).strip()
    if callee.type == "member_expression":
      receiver_node = callee.child_by_field_name("object")
      method_node = callee.child_by_field_name("property")
      receiver = (_node_text(receiver_node, source).strip()
                  if receiver_node is not None else "")
      method = (_node_text(method_node, source).strip()
                if method_node is not None else "")
      if receiver == "this":
        return CallEdge(receiver=receiver, callee_name=method, call_kind="self")
      return CallEdge(receiver=receiver, callee_name=method, call_kind="attribute")
    return CallEdge(callee_name=callee_text, call_kind="plain")

  def _collect_dynamic_calls(self, node, source):
    """``this.<attr>.<method>()`` chains: dynamism by construction.

    ``this.method()`` is resolvable to the enclosing class, but
    ``this.helper.method()`` is not: ``helper`` is an attribute set at
    runtime. Recorded so the gate can bind candidates from
    intra-package symbols (mirrors the Python ``self.`` rule).
    """
    dynamics = []
    stack = [node]
    while stack:
      current = stack.pop()
      for child in current.named_children:
        if child.type in ("function_declaration", "function_expression",
                          "arrow_function", "generator_function", "class",
                          "class_declaration"):
          continue
        if child.type == "call_expression":
          callee = child.child_by_field_name("function")
          if callee is not None and callee.type == "member_expression":
            receiver_node = callee.child_by_field_name("object")
            if receiver_node is not None:
              receiver = _node_text(receiver_node, source).strip()
              if receiver.startswith("this.") and receiver != "this":
                method_node = callee.child_by_field_name("property")
                dynamics.append(
                    DynamicCall(
                        receiver_expr=receiver,
                        method_name=(_node_text(method_node, source).strip()
                                     if method_node is not None else ""),
                    ))
        stack.append(child)
    return dynamics

  def _comment_index(self, root, source):
    """Every comment node in the file as (start, end, lines), 0-based.

    JS comments are ``//`` line comments and ``/* */`` blocks; the
    Python normalizer strips ``#`` markers, so block-comment stars are
    trimmed here before the shared join. Doc-block extraction for JS
    mirrors the leading-comment rule: adjacency to the definition.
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


class _HeaderData:
  """Internal carrier for `_collect_header` results before wrapping."""

  __slots__ = ("import_lines", "bindings", "constants", "symbols")

  def __init__(self, import_lines, bindings, constants, symbols):
    self.import_lines = import_lines
    self.bindings = bindings
    self.constants = constants
    self.symbols = symbols


def _strip_relative_suffix(spec):
  """Normalize a relative specifier to its extension-less body.

  ``./x.js`` → ``./x``; ``./lib/index.js`` → ``./lib`` (``index``
  collapses to its directory, matching Node's directory resolution
  and the `local_module_names` anchors). An extension-less spelling
  passes through unchanged.
  """
  body = spec
  for suffix in sorted(_RELATIVE_SUFFIXES[1:], key=len, reverse=True):
    if not body.endswith(suffix):
      continue
    stripped = body[:-len(suffix)]
    if stripped.endswith("/index") or stripped == "./index":
      stripped = stripped[:-len("index")]
    return stripped
  return body


def _unquote(text):
  """Strip surrounding quotes from an import source string node."""
  text = text.strip()
  if len(text) >= 2 and text[0] in "\"'" and text[-1] == text[0]:
    return text[1:-1]
  return text


def _require_spec(declarator, source):
  """Specifier of one ``const x = require("y")`` declarator."""
  value = declarator.child_by_field_name("value")
  if value is None or value.type != "call_expression":
    return None
  callee = value.child_by_field_name("function")
  if callee is None or _node_text(callee, source).strip() != "require":
    return None
  arguments = value.child_by_field_name("arguments")
  if arguments is None or not arguments.named_children:
    return None
  first = arguments.named_children[0]
  if first.type != "string":
    return None
  return _unquote(_node_text(first, source))


def _require_bound_name(declarator, source):
  """Left-hand binding name of one ``const x = require(..)`` declarator."""
  left = declarator.child_by_field_name("name")
  if left is None:
    return None
  return _node_text(left, source).strip()
