"""libclang-ng-backed semantic extraction fallback for C++.

Route here only when the structural (tree-sitter) C++ parse is
suspect: macro-heavy headers (``FMT_BEGIN_NAMESPACE``-style
namespace-opening macros) mis-parse into ERROR or bogus nodes and lose
all namespace context — the preprocessor is the only honest fix. A
real Clang frontend resolves macros semantically, so qualified names
are correct by construction.

Design notes:
  * **Wrapper TU**: libclang cannot load a bare header as a
    translation unit (it's not a TU without a compilation entry);
    files are parsed through a one-line ``#include "..."`` wrapper
    into a virtual file, pointed at the real content via
    ``unsaved_files``.
  * **Fail-safe**: any load/parse/extraction failure raises
    `ClangUnavailable` so the adapter can fall back to the structural
    result (today's behavior) instead of failing the pipeline.
  * **Determinism**: same content -> same cursor walk -> same symbol
    list. `ClangUnavailable` is cached so repeated routing probes stay
    cheap.
  * **Instance-owned state**: the Index memo, the availability latch
    and the toolchain prefix live on ``ClangBackend`` instances — no
    mutable module globals, no locking (production code reaches
    libclang only through spawned children; instances share one
    process only in tests and rigs).
"""

import os
import re

from ai_librarian.parsing.comments import normalize_cpp_comment, preceding_block


def comment_index(tu, files):
  """COMMENT tokens of the given files within ``tu``, grouped by file.

  Args:
    tu: libclang TranslationUnit the files were parsed in.
    files: Iterable of ``(realpath, byte_size)`` pairs to tokenize.
      Files the TU does not know (``tu.get_file`` returns None — e.g.
      headers outside this batch's closure) are skipped, so callers
      may pass the whole package snapshot.

  Returns:
    ``{realpath: [(start_line0, end_line0, lines), ...]}`` with
    0-based lines, matching the index shape ``preceding_block``
    consumes. Tokenizing the wrapper TU cursor directly would only
    ever see the wrapper's own ``#include`` lines, hence the explicit
    per-file extents. Any per-file failure degrades to "no comments
    for that file" rather than failing extraction — comments are
    documentation context, never load-bearing for symbol discovery.
  """
  from clang import cindex

  index = {}
  for real, size in files:
    try:
      tu_file = tu.get_file(real)
      if tu_file is None:
        continue
      start = cindex.SourceLocation.from_offset(tu, tu_file, 0)
      end = cindex.SourceLocation.from_offset(tu, tu_file, size)
      extent = cindex.SourceRange.from_locations(start, end)
      entries = []
      for tok in tu.get_tokens(extent=extent):
        if tok.kind.name != "COMMENT":
          continue
        start0 = tok.location.line - 1
        end0 = start0 + tok.spelling.count("\\n")
        entries.append((start0, end0, normalize_cpp_comment(tok.spelling)))
    except Exception:  # best-effort documentation context
      continue
    if entries:
      entries.sort(key=lambda item: item[0])
      index[real] = entries
  return index


def leading_comments_for(index, realpath, extent_start_line):
  """preceding_block lookup for one cursor extent (1-based start)."""
  if not index:
    return ""
  return preceding_block(index.get(realpath, ()), extent_start_line - 1)


class ClangBackend:
  """Owns the libclang index and per-process availability state.

  Instances are constructed by callers (tests construct their own);
  production code never does — the pipeline talks to libclang only
  through spawned children (parsing/worker.py). No locking: libclang
  never runs in a threaded parent context anymore.
  """

  def __init__(self):
    self._index = None
    self._failed = False
    self._toolchain_prefix = None
    self._system_include_dirs = None

  def index(self):
    """Lazily create the memoized Index; raises ClangUnavailable once.

    After a failure the latch keeps refusing, so every subsequent call
    fails fast without re-probing the environment (mirrors the old
    module-global behavior, minus the module global).
    """
    if self._index is not None:
      return self._index
    if self._failed:
      raise ClangUnavailable("libclang failed earlier in this process")
    if self._index is None:
      try:
        from clang import cindex
      except ImportError as exc:
        self._failed = True
        raise ClangUnavailable("clang bindings not installed") from exc
      # One-shot process constraint: the bindings reject a second
      # ``Config.set_library_file`` (the old module-global memo
      # enforced this by accident). A second backend instance in the
      # same process shares the already-configured library instead of
      # re-configuring it.
      if not cindex.conf.loaded:
        try:
          cindex.Config.set_library_file(_library_path())
        except Exception as exc:  # pragma: no cover - environment probe
          self._failed = True
          raise ClangUnavailable(f"libclang library not found: {exc}") from exc
      self._index = cindex.Index.create()
    return self._index

  def toolchain_prefix(self):
    """Dir of the loaded libclang shared object (realpath).

    The clang binary's own headers (libc++, builtin includes) are
    loaded from this prefix — e.g.
    ``.../site-packages/clang/native/libcxx/algorithm`` — so resolution
    events under it are toolchain evidence without any hand-curated
    directory list. System dirs (``/usr/include``) are deliberately NOT
    under it: installable packages (boost etc.) install there and must
    fall through to the registry ladder like any other external root.
    """
    if self._toolchain_prefix is None:
      self._toolchain_prefix = os.path.dirname(os.path.realpath(_library_path()))
    return self._toolchain_prefix

  def system_include_dirs(self):
    """Real system include directories from the toolchain itself.

    The three-case include rule (see ``CppAdapter.is_builtin_import``)
    classifies bracket includes by *existence under these directories*
    — never by curated name lists. Probed from a compiler driver
    (clang preferred, then gcc/cc aliases — see ``_COMPILER_BINARIES``),
    whose ``-E -v`` output lists exactly the directories a
    preprocessor searches for bracket includes.

    No compiler driver on the host degrades gracefully: the caller
    gets an empty tuple and falls back to the adapter's
    compiler-internal fallback set (names only, no existence check).
    """
    if self._system_include_dirs is None:
      self._system_include_dirs = tuple(_probe_system_include_dirs())
    return self._system_include_dirs

  def parse_tu(self,
               tu_path,
               wrapper_name,
               content,
               include_root=None,
               extra_flags=None):
    """Build a wrapper-TU for one header; returns the clang TranslationUnit.

    ``extra_flags`` (compile_commands.json semantic flags)
    extend the heuristic wrapper argv; a DB-provided ``-std`` replaces
    the heuristic ``-std=c++17`` (clang keeps the last ``-std``).
    """
    from clang import cindex

    wrapper = f'#include "{tu_path}"\n'
    flags = list(extra_flags or ())
    if not any(flag == "-std" or flag.startswith("-std=") for flag in flags):
      flags.insert(0, "-std=c++17")
    try:
      return self.index().parse(
          wrapper_name,
          args=[
              *flags,
              f"-I{os.path.dirname(tu_path) or '.'}",
              # Angle-bracket includes (`<nlohmann/detail/...>`) resolve
              # against the package root, not the file's own directory;
              # without this the wrapper TU misses the include chain
              # that carries the macro definitions opening the
              # namespaces, and every symbol loses its prefix.
              f"-I{include_root or os.path.dirname(tu_path) or '.'}",
          ],
          unsaved_files=[(wrapper_name, wrapper), (tu_path, content)],
          # KEEP_GOING: fmt-style headers have recoverable diags; a hard
          # fatal would abort symbol extraction entirely.
          # SKIP_FUNCTION_BODIES: speed — bodies are re-walked lazily.
          # DETAILED_PREPROCESSING_RECORD: MACRO_DEFINITION cursors
          # become part of the walk (the symbol layer emits ``#define``
          # globals and header constants from them).
          options=(cindex.TranslationUnit.PARSE_SKIP_FUNCTION_BODIES |
                   cindex.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD),
      )
    except cindex.TranslationUnitLoadError as exc:
      raise ClangUnavailable(f"TU load failed for {tu_path}: {exc}") from exc

  def parse_file(self, file_path, content, package_root=None, extra_flags=None):
    """Extract symbols from one C++ header via libclang (wrapper TU).

    Args:
      file_path: Package-root-relative path (or absolute when the
        caller passes ``package_root``).
      content: Source text of the header.
      package_root: Absolute package root for relative-path mapping.
      extra_flags: compile_commands.json semantic flags for this file
        (the per-file rescue ladder's share of the flag unification).

    Returns:
      ParseResult with ``backend="libclang"``.

    Raises:
      ClangUnavailable: lib missing, TU fatal, or extraction failure.
    """
    real = os.path.realpath(file_path)
    if not os.path.exists(real):
      raise ClangUnavailable(f"file vanished: {file_path}")
    root = os.path.realpath(package_root) if package_root else os.path.dirname(real)
    tu = self.parse_tu(real,
                       _wrapper_name(real),
                       content,
                       include_root=root,
                       extra_flags=extra_flags)
    symbols = []
    comments_by_file = comment_index(tu, [(real, len(content.encode("utf-8")))])
    self.walk_symbols(tu.cursor, symbols, real, root, comments_by_file)
    imports = _scan_imports(content)
    header = _collect_header(tu.cursor, real)
    return _make_result(symbols, imports, header)

  def walk_symbols(self, cursor, out, file_path, package_root, comments_by_file=()):
    """Pre-order extraction: map clang cursors into ExtractedSymbol.

    The pre-order walk carries a ``seen_ids`` map from class cursors to
    their emitted symbol ids so that `CXX_METHOD` members (kind
    ``method``) can set the store-mandated ``parent_symbol_id``.
    """
    seen_ids = {}
    target_real = os.path.realpath(file_path)
    for c in cursor.walk_preorder():
      kind = c.kind.name
      if kind in SKIP_KINDS:
        continue
      if kind == "VAR_DECL" and is_function_local(c):
        continue
      mapped = KIND_MAP.get(kind)
      if mapped is None:
        continue
      ckind, _ = mapped
      # Macro cursors attribute to the defining file too, but their
      # location.file is the *preprocessing* record's file; same filter
      # applies. Macro spellings never carry the ``std::`` guard noise.
      loc = c.location.file
      if loc is None or os.path.realpath(loc.name) != target_real:
        continue
      # Store contract: paths are package-root-relative.
      rel = os.path.relpath(loc.name, package_root).replace(os.sep, "/")
      qname = qualified_name(c)
      if not c.spelling or not qname:
        continue
      # System-library leakage guard: nested members of std templates
      # (e.g. std::iterator_traits::iterator_category) are attributed to
      # the instantiating header by clang, so the file filter alone lets
      # them through. The package's public API never starts with std::.
      if qname.startswith("std::"):
        continue
      parent_ref = c.semantic_parent
      parent_id = None
      if ckind == "method":
        parent_key = (parent_ref.kind.name, str(parent_ref.get_usr()))
        parent_id = seen_ids.get(parent_key)
        if parent_id is None:
          # Parent class was filtered out (e.g. defined in another file in
          # a multi-header chain): the method cannot anchor without it.
          continue
      # clang line numbers are 1-based already (unlike tree-sitter's
      # 0-based points) — no offset here.
      start = c.extent.start.line
      end = c.extent.end.line
      # Full-declaration signature (``constexpr double kPi = 3.14159;``
      # instead of just ``kPi``): slice the raw tokens the cursor
      # covers. Macro cursors already spell the full directive.
      if kind == "MACRO_DEFINITION":
        # Spelling is the name; the extent carries ``#define NAME value``.
        tokens = [t.spelling for t in c.get_tokens()]
        signature = " ".join(tokens) if tokens else c.spelling
      else:
        signature = _extent_text(c)
      from ai_librarian.models import ExtractedSymbol

      symbol_id = ExtractedSymbol.make_symbol_id("", qname)
      seen_ids[(kind, str(c.get_usr()))] = symbol_id
      is_callable = ckind in ("function", "method")
      body_calls = ()
      if is_callable and c.is_definition():
        body_calls = collect_calls(c)
      out.append(
          ExtractedSymbol(
              symbol_id=symbol_id,
              kind=ckind,
              qualified_name=qname,
              signature=signature,
              relative_path=rel,
              start_line=start,
              end_line=end,
              # Deterministic content hash for clang-sourced symbols: the
              # USR is the semantic identity (rename-in = new symbol), which
              # tree-sitter's AST serialization can't provide here.
              ast_hash=usr_hash(c),
              docstring="",
              leading_comments=leading_comments_for(comments_by_file, target_real,
                                                    c.extent.start.line),
              keywords=(),
              calls=body_calls,
              parent_symbol_id=parent_id,
              # Model contract: has_body=False is only meaningful for
              # callables (header decls later defined out of line).
              has_body=(bool(c.is_definition()) if is_callable else True),
          ))


class ClangUnavailable(Exception):
  """libclang can't be used for this file (missing lib, parse fatal)."""


def _library_path():
  """Locate the bundled static libclang shared object of libclang-ng."""
  import clang
  root = os.path.dirname(os.path.dirname(os.path.abspath(clang.__file__)))
  candidate = os.path.join(root, "clang", "native", "libclang.so")
  if os.path.exists(candidate):
    return candidate
  raise ClangUnavailable(f"no bundled libclang.so at {candidate}")


#: Compiler drivers whose ``-E -v`` output carries the standard
#: ``#include <...> search starts here:`` block. Preferred first:
#: clang matches the bundled libclang; ``cc``/``c++`` are the portable
#: aliases that resolve to gcc (Linux) or clang (macOS) — gcc prints
#: the same include-search block, and the *system* dirs it reports are
#: exactly what a preprocessor searches for case-2 classification.
_COMPILER_BINARIES = ("clang", "clang++", "gcc", "g++", "cc", "c++")


def _clang_binary_path():
  """Path of a usable compiler driver, or None when none is installed.

  The pip ``clang`` wheel may bundle a driver (``clang`` next to the
  native lib); the system toolchain is the portable fallback. Uses
  ``shutil.which`` so PATH, symlinks, and the ``cc``/``c++`` aliases
  all resolve through one lookup.
  """
  import shutil
  try:
    import clang
    root = os.path.dirname(os.path.dirname(os.path.abspath(clang.__file__)))
    bundled = os.path.join(root, "clang", "native")
    for name in _COMPILER_BINARIES:
      found = shutil.which(name, path=bundled)
      if found:
        return found
    for name in _COMPILER_BINARIES:
      found = shutil.which(name)
      if found:
        return found
    return None
  except Exception:  # pragma: no cover - import failure means no clang
    return None


def _probe_system_include_dirs():
  """Real system include directories: the toolchain's own answer.

  ``clang -E -xc++ -v /dev/null`` prints the exact include search list
  the compiler itself uses (between the ``#include <...> search starts
  here:`` and ``End of search list.`` markers). These are the
  directories case 2 of the three-case include rule checks *existence*
  against — no curated list can be authoritative here.

  Returns an empty tuple when no clang binary is installed; the caller
  then falls back to the adapter's compiler-internal name set.
  """
  import subprocess
  binary = _clang_binary_path()
  if not binary:
    return ()
  try:
    probe = subprocess.run([binary, "-E", "-xc++", "-v", os.devnull],
                           capture_output=True,
                           text=True,
                           timeout=30,
                           check=False)
  except (OSError, subprocess.SubprocessError):  # pragma: no cover
    return ()
  match = re.search(
      r"#include <\.\.\.> search starts here:\n(.*?)End of search list\.",
      probe.stderr,
      re.DOTALL,
  )
  if not match:
    return ()
  dirs = []
  for line in match.group(1).splitlines():
    stripped = line.strip()
    if stripped and os.path.isdir(stripped):
      dirs.append(os.path.realpath(stripped))
  return dirs


KIND_MAP = {
    "CLASS_DECL": ("class", True),
    "STRUCT_DECL": ("struct", True),
    "CLASS_TEMPLATE": ("struct", True),
    "FUNCTION_DECL": ("function", True),
    "CXX_METHOD": ("method", True),
    # Out-of-line ctor/dtor definitions (``X::~X() {}`` in a .cc) are
    # separate cursor kinds; without them every destructor/constructor
    # vanished from the walk and header-declared classes lost their
    # special members to whatever header spelled them first.
    "CONSTRUCTOR": ("method", True),
    "DESTRUCTOR": ("method", True),
    "FUNCTION_TEMPLATE": ("function", True),
    "VAR_DECL": ("global", False),
    "TYPEDEF_DECL": ("global", False),
    "NAMESPACE_ALIAS": ("global", False),
    "TYPE_ALIAS_DECL": ("global", False),
    # Named enums land as "global" like typedefs (no dedicated symbol
    # kind); the empty-spelling guard drops anonymous ``enum { ... }``.
    "ENUM_DECL": ("global", True),
    # Enumerators ARE emitted (``const Mode::kFast = 2`` rows, like the
    # structural extractor produced): the summarization lane pins
    # enum-constant bindings, so dropping them was a capability loss.
    "ENUM_CONSTANT_DECL": ("global", True),
    # Macro definitions (``#define MAX_LEVEL 8``) reach the walk only
    # with PARSE_DETAILED_PREPROCESSING_RECORD (set in parse_tu).
    "MACRO_DEFINITION": ("global", True),
    # ``using std::any;`` style using-declarations introduce a name and
    # carry a symbol. Using-*directives* (``using namespace std;``) are
    # a different cursor kind (USING_DIRECTIVE) and stay unmapped.
    "USING_DECLARATION": ("global", False),
}
# Kinds that only qualify parents; never emitted as their own symbol.
# (No "USING_DECL": libclang has no such cursor kind — using-declarations
# are USING_DECLARATION and mapped above; directives are USING_DIRECTIVE.)
SKIP_KINDS = {"NAMESPACE", "TRANSLATION_UNIT"}

#: Semantic-parent kinds that make a VAR_DECL a function-local. Locals
#: have no cross-file identity (their qualified names repeat per parse
#: context); globals/namespace-scope variables parent to TU or
#: NAMESPACE, and static members parent to their class.
_CALLABLE_PARENT_KINDS = frozenset([
    "FUNCTION_DECL",
    "CXX_METHOD",
    "CONSTRUCTOR",
    "DESTRUCTOR",
    "FUNCTION_TEMPLATE",
    "LAMBDA_EXPR",
])


def is_function_local(cursor):
  """True when ``cursor`` is a variable local to a callable body."""
  parent = cursor.semantic_parent
  return parent is not None and parent.kind.name in _CALLABLE_PARENT_KINDS


def _extent_text(cursor):
  """The raw source text one cursor covers (single-line signature).

  Slices the cursor extent's first line, whitespace-collapsed —
  ``constexpr double kPi = 3.14159;`` instead of the bare spelling
  ``kPi``. Multi-line extents (function bodies skipped by the parse
  flag; long initializers) collapse to the declaration head, which is
  the summarization-relevant part.
  """
  tu = cursor.translation_unit
  if tu is None:
    return cursor.spelling
  try:
    tokens = list(cursor.get_tokens())
  except Exception:
    return cursor.spelling
  if not tokens:
    return cursor.spelling
  first_line = tokens[0].location.line
  parts = [t.spelling for t in tokens if t.location.line == first_line]
  return " ".join(parts) if parts else cursor.spelling


def _directive_text(cursor, kind=None):
  """Preprocessor-directive text from tokens.

  ``#include <vector>`` reads naturally as ``#<cmd>`` + argument. A
  macro cursor's tokens start at the *name* (clang drops ``#define``),
  so a MACRO_DEFINITION restores that prefix explicitly.
  """
  tokens = [t.spelling for t in cursor.get_tokens()]
  if kind == "MACRO_DEFINITION":
    name = cursor.spelling
    body = tokens[1:] if tokens and tokens[0] == name else tokens
    return f"#define {name} " + " ".join(body)
  if len(tokens) < 2 or tokens[0] != "#":
    return " ".join(tokens) or cursor.spelling
  return f"#{tokens[1]} " + "".join(tokens[2:])


def _joined_extents(cursor):
  """Full-cursor extent text, per line, token-joined (multi-line safe).

  Unlike ``_extent_text`` (first line only), this keeps every line the
  cursor covers — the right shape for using-directives and include
  lines, which are single-line anyway but must not lose the ``#``.
  """
  try:
    tokens = list(cursor.get_tokens())
  except Exception:
    return cursor.spelling
  if not tokens:
    return cursor.spelling
  lines = {}
  for t in tokens:
    lines.setdefault(t.location.line, []).append(t.spelling)
  return "\n".join(" ".join(parts) for _line, parts in sorted(lines.items()))


def qualified_name(cursor):
  """Semantic-parent chain up to the TU, skipping inline namespaces.

  The walk stops at TRANSLATION_UNIT: crossing it would prefix the
  wrapper filename into every name.
  """
  parts = []
  cur = cursor
  while cur is not None and cur.kind.name != "TRANSLATION_UNIT":
    if cur.kind.name == "NAMESPACE" and _inline_namespace(cur):
      cur = cur.semantic_parent
      continue
    parts.append(cur.spelling)
    cur = cur.semantic_parent
  return "::".join(reversed(parts))


def _inline_namespace(cursor):
  """True when a NAMESPACE cursor carries an ``inline`` specifier.

  Uses the stable C API (``clang_Cursor_isInlineNamespace``, LLVM >= 13)
  via ctypes: the Python bindings don't expose it, and the token-text
  fallback misfires on macro-expanded namespace opens, where the token
  stream isn't attributed to the cursor.
  """
  import ctypes

  from clang import cindex

  lib = cindex.conf.lib
  fn = lib.clang_Cursor_isInlineNamespace
  fn.restype = ctypes.c_int
  fn.argtypes = [cindex.Cursor]  # Cursor IS the CXCursor struct
  return bool(fn(cursor))


def collect_calls(cursor):
  """Call sites inside one callable's body, read off the clang AST.

  One CallEdge per call expression (the CALL_EXPR family) with the
  referenced declaration's spelling as the callee name; dependent
  calls (``referenced`` is None, uninstantiated templates) fall back
  to the expression spelling. All sites are kept as evidence —
  resolution and package filtering happen in the graph stage, matching
  the structural backend's contract.

  When ``referenced`` resolves to a declaration cursor, the edge also
  carries *declaration evidence*: the declared qualified path (built
  by ``qualified_name``, inline namespaces transparent) and the
  realpath of the file that declares it. Attributing by the declared
  home instead of the call's spelling is what lets ``Eigen::Matrix``
  attribute to root ``eigen3`` while the callee is spelled with the
  namespace ``Eigen``. Spelling-only edges (dependent templates) keep
  today's shape — evidence degrades to "unknown", never to a wrong
  verdict.
  """
  from clang import cindex

  from ai_librarian.models import CallEdge

  # libclang reports member/operator/constructor calls as CALL_EXPR.
  kinds = {cindex.CursorKind.CALL_EXPR}
  edges = []
  # Explicit stack, not ``walk_preorder``: the recursive binding
  # generator throws RecursionError inside its ctypes visitor on deep
  # template bodies (abseil-style), truncating call extraction
  # mid-function. Same pre-order, bounded Python depth.
  stack = [cursor]
  while stack:
    child = stack.pop()
    stack.extend(reversed(list(child.get_children())))
    if child.kind not in kinds:
      continue
    ref = child.referenced
    name = ref.spelling if ref is not None and ref.spelling else child.spelling
    if not name:
      # Dependent template calls (``eval<eval_statements>(expr)``)
      # carry an empty spelling AND no referenced decl: the callee
      # name is the expression's first token (never a bare paren).
      for token in child.get_tokens():
        if token.spelling and token.spelling not in ("(",):
          name = token.spelling
          break
    if not name:
      continue
    declared_path = None
    declared_file = None
    if ref is not None and ref.spelling:
      declared_path = qualified_name(ref)
      decl_loc = ref.location.file
      if decl_loc is not None and decl_loc.name:
        declared_file = os.path.realpath(decl_loc.name)
    # Member-call shape from the expression's own tokens: ``t.f(x)``
    # carries the receiver before the ``.``/``->`` operator, while a
    # plain ``f(x)`` opens with the callee name and an immediate paren.
    call_kind = "plain"
    receiver = ""
    expr_tokens = [t.spelling for t in child.get_tokens()]
    if expr_tokens and expr_tokens[0] != name:
      operator = "." if "." in expr_tokens else ("->" if "->" in expr_tokens else None)
      if operator is not None:
        op_index = expr_tokens.index(operator)
        receiver = "".join(expr_tokens[:op_index])
        call_kind = "attribute"
    edges.append(
        CallEdge(receiver=receiver,
                 callee_name=name,
                 call_kind=call_kind,
                 declared_path=declared_path,
                 declared_file=declared_file))
  return tuple(edges)


def usr_hash(cursor):
  """Deterministic hash over the cursor's USR (semantic identity)."""
  import hashlib

  usr = str(cursor.get_usr())
  if not usr:
    usr = f"{cursor.kind.name}:{cursor.spelling}:{cursor.extent.start.line}"
  return hashlib.sha256(usr.encode("utf-8")).hexdigest()


def _wrapper_name(real_path):
  import hashlib

  digest = hashlib.sha1(real_path.encode("utf-8")).hexdigest()[:12]
  return f"__ai_librarian_wrapper_{digest}.cpp"


def _scan_imports(content):
  """Extract raw ``#include`` spellings with the same split the
  structural adapter uses: ``<...>`` kept verbatim as system includes,
  ``"..."`` stripped to a bare relative path as local wiring.

  A text scan rather than TU references: clang's include records need a
  detailed preprocessing record flag to exist at all, and their
  resolved target basenames can differ from the written spelling
  (``<cstdio>`` resolves to ``stdio.h`` on glibc) — the import gate
  requires the *written* form.
  """
  from ai_librarian.models import ModuleImports

  system, local = [], []
  for line in content.splitlines():
    stripped = line.strip()
    if not stripped.startswith("#"):
      continue
    body = stripped[1:].lstrip()
    if not body.startswith("include"):
      continue
    rest = body[len("include"):]
    # Directive argument may carry a trailing comment
    # (``#include <fstream>  // std::filebuf``).
    match = re.match(r'(<[^>]+>|"[^"\n]+")', rest.strip())
    if match is None:
      continue
    spelling = match.group(1)
    if spelling.startswith("<"):
      system.append(spelling)
    else:
      local.append(spelling[1:-1])
  return ModuleImports.build(imports={"cpp_system": system, "cpp_local": local})


def _collect_header(tu_cursor, target_real):
  """ModuleHeader for one file: single pass, one cursor at a time.

  Constants fold macro definitions and namespace-scope variable
  initializers into ``(name, value_preview)`` pairs; using-*directives*
  and include lines round out the prompt-context header.
  """
  from ai_librarian.parsing.base import ModuleHeader

  constants, using, import_lines = [], [], []
  for c in tu_cursor.walk_preorder():
    loc = c.location.file
    if loc is None or os.path.realpath(loc.name) != target_real:
      continue
    kind = c.kind.name
    if kind == "USING_DIRECTIVE":
      using.append(_joined_extents(c))
    elif kind == "MACRO_DEFINITION":
      name = c.spelling
      directive = _directive_text(c, kind)
      value = directive[len(f"#define {name}"):].strip()
      constants.append((name, value))
    elif kind == "INCLUSION_DIRECTIVE":
      import_lines.append(_directive_text(c))
    elif kind == "ENUM_CONSTANT_DECL":
      constants.append((c.spelling, _extent_text(c)))
    elif kind == "VAR_DECL" and not is_function_local(c):
      tokens = [t.spelling for t in c.get_tokens()]
      if "=" in tokens:
        value = " ".join(tokens[tokens.index("=") + 1:])
        constants.append((c.spelling, value.rstrip(";")))
  return ModuleHeader(import_lines=tuple(import_lines),
                      bindings=(),
                      using_directives=tuple(using),
                      constants=tuple(constants))


def _make_result(symbols, imports, header=None):
  from ai_librarian.parsing.base import ModuleHeader, ParseResult

  return ParseResult(symbols=symbols,
                     module_imports=imports,
                     module_header=header or ModuleHeader(),
                     backend="libclang")
