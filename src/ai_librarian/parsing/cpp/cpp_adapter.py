"""Language adapter for C++ sources.

Extracts free functions, classes/structs, namespaces (qualified with
``::``), and primary templates, plus member functions declared in-class
and *defined out of line* (``Shape::helper()``). Because a C++ symbol
often spans two files — declaration in a header, definition in an
``.cpp`` — extraction is per-file here and **merge happens at the
package level** (see ``merge_header_and_impl``): per-file extraction marks
body-less member declarations so the merge step can pair them with
their out-of-line definitions.

Data flow per C++ file:

  source text -> libclang translation unit -> AST walk ->
    ExtractedSymbol per definition (name, qualified_name with :: scope,
    kind, signature, line spans, ast_hash) +
    ModuleImports{cpp_system: [<...>], cpp_local: ["..."]} +
    ModuleHeader (top-of-file comments)

Import bracket spellings are preserved (<...> for system, "..." for
local) so the ImportGate can distinguish them later:
  - cpp_system: #include <vector> -> KNOWN (language header)
  - cpp_local: #include "foo.h" -> INTERNAL (same package) or EXTERNAL

Symbol span coverage: the clang pass attributes each cursor by
``cursor.location.file``, so headers pulled in by multiple TUs are
attributed to their defining file.

Why package-level merge: a C++ symbol's declaration and definition
often live in different files. The passes extract what is visible in
one TU; `merge_header_and_impl` (called at the pipeline level) pairs
body-less declarations with their out-of-line definitions to produce
complete symbol records.

Design notes:

 * *Why merge at package level, not per file?* A single
  per-file call sees one file; pairing a header with its impl
  requires the whole file set. Keeping per-file extraction pure
  ("the adapter never touches the filesystem") and making the
  merge a pure function of ``list[ParseResult]`` keeps both testable.
* *Why `#include <x>` vs `#include "x"` split?* Angle-bracket includes
  are the ecosystem signal (stdlib/boost/Eigen — KnownEcosystemRegistry
  input); quoted includes are intra-package wiring. They must not be
  conflated, or the Phase 3 INTERNAL/EXTERNAL gate gets noise.
* *Why record both decl and def spans?* ``coordinates`` point at
  the definition (fetch_symbol_source shows the body);
  ``decl_coordinates`` point at the header declaration (where an agent
  would read the interface). For in-class definitions the spans coincide.
"""

import os

from ai_librarian.models import ModuleImports
from ai_librarian.parsing.base import (
    LanguageAdapter,
    ParseError,
    ParseResult,
    register_adapter,
)
from ai_librarian.parsing.cpp.compile_db import _entry_rel, load_compile_db
from ai_librarian.parsing.cpp.cpp_scan import _CppScanMixin
from ai_librarian.parsing.cpp.cpp_walk import _CppWalkMixin
from ai_librarian.parsing.proto import ParseRequest

__all__ = ["CppAdapter", "merge_header_and_impl"]


def _header_from_payload(payload):
  """ModuleHeader from a worker's ``headers_by_file`` entry (or None).

  The wire payload is a plain dict (constants/using/import lists);
  ``None`` or an empty payload maps to the empty ModuleHeader.
  """
  from ai_librarian.parsing.base import ModuleHeader

  if not payload:
    return None
  return ModuleHeader(import_lines=tuple(payload.get("import_lines") or ()),
                      bindings=(),
                      using_directives=tuple(payload.get("using_directives") or ()),
                      constants=tuple(
                          tuple(pair) for pair in payload.get("constants") or ()))


def _resolve_file(file_path, package_root):
  """Resolve the on-disk file for the semantic backend.

  The adapter contract passes package-root-relative paths; the
  semantic backend needs an absolute path that exists on disk for
  include resolution. ``package_root`` (absolute workspace root,
  passed by the pipeline) is the anchor; without it, ``abspath``
  against the process cwd is the only option and a missing file
  surfaces as `FileNotFoundError` (cascade falls back to structural).
  """
  if package_root:
    candidate = os.path.join(package_root, file_path)
  else:
    candidate = os.path.abspath(file_path)
  if not os.path.exists(candidate):
    raise FileNotFoundError(file_path)
  return candidate


#: GOVERNING RULE (three-case include classification):
#:
#:   1. An include whose target exists in the package's own source
#:      tree (all paths registered relative to its include root at
#:      package-scan start) is a LOCAL/INTERNAL include.
#:   2. An include whose target exists under the toolchain's real
#:      system include directories is a SYSTEM include of a globally
#:      known package ("foo") — the LLM knows it; no indexing, no
#:      websearch.
#:   3. Found in neither place, it names an EXTERNAL package ("foo")
#:      that must be found and indexed.
#:
#: Case 1 is :meth:`CppAdapter.local_module_names`; case 2 is
#: :meth:`CppAdapter.is_builtin_import` against
#: ``ClangBackend.system_include_dirs()``; case 3 is the fallthrough.
#: Classification is by path *existence*, never by curated name lists.
#:
#: The set below is only the no-toolchain fallback: first segments of
#: bracket includes that name compiler-provided extension namespaces
#: (``bits/``, ``sys/``, ...). Their include dirs are famously stable
#: per compiler family, so a name-only degradation stays correct for
#: them when no clang binary is available for the real probe; every
#: platform name from the old ad-hoc tail ("sanitizer" through
#: "emscripten") is gone — those are decided by existence now, or
#: honestly case 3.
_COMPILER_INTERNAL_DIRS = frozenset((
    "ext",
    "bits",
    "sys",
    "gnu",
    "asm",
    "config",
    "debug",
    "experimental",
    "x86_64-linux-gnu",
))


@register_adapter
class CppAdapter(_CppScanMixin, _CppWalkMixin, LanguageAdapter):
  """libclang extractor; see module docstring for semantics.

  All parsing is clang semantics through the worker wiring in
  ``self.parse_ctx`` (one whole-package pass plus synthetic
  single-file passes for stragglers; see `parse`). The adapter never
  links libclang itself — the isolation rule: the parse child does.
  Without a wired context, `parse` raises (no structural fallback
  exists to degrade into).

  The adapter also implements this language's import grammar for every
  downstream stage (see ``base.LanguageAdapter`` for the hook
  contract). C++ import strings are *include directives*, kept in
  written form (``<ext/stdio_filebuf.h>``, ``"core.h"``):

  * ``import_roots`` — for bracket includes, the first two path
    segments (``<nlohmann/detail/...>`` may anchor at ``nlohmann`` or
    ``nlohmann/detail``); for quoted includes, the whole body: they
    resolve *first* against the including file's own directory, so
    ``"detail/schema.hpp"`` is a sibling and a package-wide candidate
    check on the leading segment would silently misclassify.
  * ``BUILTIN_ROOTS`` — compiler-internal extension dirs (see
    :data:`_TOOLCHAIN_INCLUDE_DIRS` for the full decision trail);
    empty for quoted includes, which never name the toolchain.
  * ``normalize_root`` — inherited from the base class (lowercase +
    ``-``→``_``): matching is case-insensitive for every language in
    today's behavior; see the base-class note on the collision wart.
  * ``local_module_names`` — directory-prefix chains, so a quoted
    include ``"detail/base.h"`` matches the ``detail`` anchor and
    fmt's flat ``"core.h"`` matches the full path, INTERNAL before
    any package-wide check.
  * ``lane_key`` — the first non-empty root candidate, ``"cpp:"``-
    prefixed for include strings, so the websearch lane searches a
    *package* (the umbrella root) rather than one header file.
  * ``search_query`` — ``"<root> C++ library <apis>"``.
  * ``IMPORT_GROUPS`` — the ``cpp_system``/``cpp_local`` split:
    angle-bracket includes vs quoted includes. The grouping matters
    because the registry matches ecosystem headers like
    ``<boost/optional.hpp>`` while ``"geometry/shape.hpp"`` is
    package wiring — and the gate's ordering (local before registry)
    falls out of the *groups*, not the strings.
  """

  LANGUAGE_NAME = "cpp"
  EXTENSIONS = (".cpp", ".cc", ".cxx", ".hpp", ".hh", ".h", ".hxx")
  IMPORT_GROUPS = ("cpp_local", "cpp_system")
  WORKER_KIND = "clang"
  DECLARED_FILE_ATTRIBUTION = True
  MANIFEST_KINDS = ("cmake", "conanfile", "vcpkg")
  #: Name-only fallback for case 2 when no toolchain is probeable
  #: (see the module-level GOVERNING RULE comment).
  BUILTIN_ROOTS = _COMPILER_INTERNAL_DIRS

  def parse(self, files):
    """Parse the package's C++ files, clang-only.

    Every file is extracted by libclang semantics — one whole-package
    pass when a compile DB (or heuristic flags) resolves the batch,
    plus one synthetic single-file pass per file the package pass did
    not cover (stray headers, orphans, files with no flag group). The
    tree-sitter structural cascade is gone: C++ attribution needs the
    real preprocessor, and a per-file structural spelling-walk cannot
    provide it. Files the semantic pass cannot parse at all are
    returned as ``None`` (soft failure, caller records it); a missing
    worker raises — there is no structural fallback to degrade into.
    """
    if self.parse_ctx is None or self.parse_ctx.run_parse is None:
      raise ParseError("C++ parse requires a wired parse context "
                       "(worker dispatch); got none")
    covered, results = self._package_pass(files)
    stragglers = [rel for rel in files if rel not in covered]
    for rel in stragglers:
      results[rel] = self._single_file_pass(rel)
    return results

  def _package_pass(self, files):
    """One whole-package clang pass; ``({covered}, {rel: result})``.

    Returns the set of files the pass attributed symbols/imports to,
    plus a ParseResult for each of them. ``None`` results (files the
    session parsed but found nothing for) are kept as real results —
    an empty-but-parsed file is a valid outcome, distinct from a soft
    failure.
    """
    workspace = os.path.realpath(self.package_root)
    ctx = self.parse_ctx
    flag_groups = (ctx.flag_groups_for(workspace)
                   if ctx.flag_groups_for is not None else None)
    request = ParseRequest(
        package_root=workspace,
        files=tuple(files),
        texts_by_rel=None,
        cache_dir=ctx.session_cache_dir,
        flag_groups=flag_groups,
        flags_schema=(ctx.flags_schema_for(flag_groups)
                      if ctx.flags_schema_for is not None else None),
        include_dirs=ctx.env_include_dirs,
        backend="clang",
    )
    reply = ctx.run_parse(request)
    if reply.failure is not None:
      raise ParseError(f"clang package pass failed: "
                       f"{reply.failure.reason} ({reply.failure.detail})")
    outcome = reply.outcome
    ctx.record_outcome(outcome)
    headers = outcome.headers_by_file or {}
    results = {}
    for rel in files:
      symbols = [s for s in outcome.symbols if s.relative_path == rel]
      imports = outcome.imports_by_file.get(rel) or ()
      header = _header_from_payload(headers.get(rel))
      covered = bool(symbols) or rel in outcome.imports_by_file
      if covered:
        results[rel] = ParseResult(symbols=symbols,
                                   module_imports=ModuleImports.build(
                                       imports=self.session_import_groups(imports)),
                                   module_header=header,
                                   backend="clang-session")
    return (set(results), results)

  def _single_file_pass(self, rel):
    """One synthetic single-file clang pass for a package-pass straggler.

    Mirrors the old rescue ladder: dispatch one file through the
    worker, keep only ``rel``'s symbols/imports. Returns ``None`` when
    the pass yields nothing for the file (soft failure — the caller
    records a parse exception; the run continues).
    """
    ctx = self.parse_ctx
    content = ctx.texts.get(rel)
    if content is None:
      try:
        full = _resolve_file(rel, self.package_root)
        with open(full, "rb") as handle:
          content = handle.read().decode("utf-8", errors="replace")
      except (FileNotFoundError, OSError):
        return None
    request = ParseRequest(
        package_root=os.path.realpath(self.package_root),
        files=[rel],
        texts_by_rel={rel: content},
        cache_dir=ctx.session_cache_dir,
        flag_groups=None,
        flags_schema=None,
        include_dirs=ctx.env_include_dirs,
        backend="clang",
    )
    reply = ctx.run_parse(request)
    if reply.failure is not None:
      return None
    outcome = reply.outcome
    symbols = [s for s in outcome.symbols if s.relative_path == rel]
    if not symbols:
      return None
    imports = outcome.imports_by_file.get(rel) or ()
    header = (outcome.headers_by_file.get(rel) or None
              if outcome.headers_by_file else None)
    return ParseResult(
        symbols=symbols,
        module_imports=ModuleImports.build(imports=self.session_import_groups(imports)),
        module_header=_header_from_payload(header),
        backend="clang-session")

  @staticmethod
  def import_roots(raw_import):
    """Root anchor tokens for one include directive.

    Bracket includes resolve against system roots, where the first
    path segment is the anchoring package (``fmt/...`` → ``fmt``) —
    but several real trees (libstdc++, nlohmann) publish headers one
    level deeper (``bits/...``, ``nlohmann/detail/...``), so the
    second segment joins the candidate set, most specific first.
    Quoted includes resolve against the *including file's directory*
    first (``"detail/schema.hpp"`` is a sibling there), so only the
    whole body is a sound anchor.

    Returns:
      tuple[str, ...]: Sanitized candidates, most specific first;
      empty for a bracket include without a directory (``<vector>``),
      which names the language's own runtime and is therefore KNOWN
      without consulting any package index.
    """
    body = (raw_import[1:-1]
            if raw_import.startswith("<") else raw_import.strip('"')).strip()
    segments = [s for s in body.replace("\\", "/").split("/") if s and s != ".."]
    if not segments:
      return ()
    if raw_import.startswith("<") and len(segments) == 1:
      return ()
    candidates = [segments[0]]
    if raw_import.startswith("<") and len(segments) >= 2:
      candidates.append(segments[1])
    return tuple(candidates)

  def declared_source_files(self, manifests):
    """Compilation-database TUs, workspace-relative (or ``None``).

    A ``compile_commands.json`` under the package root (or a
    ``build/`` directory) names the translation units the build
    actually compiles; those are the declared C++ surface. Entries
    whose TU escapes the package root contribute nothing. ``None``
    when no usable database exists — the tree walk then stands.
    CMake/Meson/Bazel readings are future work; the database alone
    is honest evidence today.
    """
    for candidate in ("compile_commands.json", "build/compile_commands.json"):
      full = os.path.join(self.package_root, *candidate.split("/"))
      if not os.path.isfile(full):
        continue
      entries = load_compile_db(full)
      if not entries:
        continue
      declared = set()
      for entry in entries:
        rel = _entry_rel(entry, self.package_root)
        if rel:
          declared.add(rel)
      if declared:
        return tuple(sorted(declared))
    del manifests
    return None

  @staticmethod
  def detect_import_roots(package_root):
    """Persisted derived anchors: below-``include/`` and ``src/`` segments.

    C++ detection is record honesty only: the
    gate's locality already comes from :meth:`local_module_names`
    (workspace chains + below-``include/`` chains), and the libclang
    session backend resolves real search paths semantically — there
    is no ``compile_commands`` harvesting and no namespace-name roots.
    The roots persisted here are the *first segments* includes anchor
    at: every directory directly below an ``include`` segment, plus a
    leading ``src`` when sources live under it. Origin ``"derived"``
    (layout convention, not a manifest claim); empty tree →
    ``((), "unknown")``.
    """
    roots = set()
    for dirpath, dirnames, filenames in os.walk(package_root):
      dirnames.sort()
      rel_dir = os.path.relpath(dirpath, package_root)
      parts = [] if rel_dir == "." else rel_dir.split(os.sep)
      for index, segment in enumerate(parts):
        if segment == "include" and index + 1 < len(parts):
          roots.add(parts[index + 1])
      if parts and parts[0] == "src" and len(parts) > 1:
        roots.add(parts[1])
      del filenames
    if not roots:
      return (), "unknown"
    return tuple(sorted(roots)), "derived"

  def local_module_names(self, rel_path, package_root):
    """Case-1 anchors: every include-root-relative chain one file lives at.

    An include whose target exists in the package's own tree is LOCAL
    (three-case rule, case 1). Directives are written *include-root
    relative* — the layout ``fubar/include/foo/baz/bar.h`` is included
    as ``<foo/baz/bar.h>`` / ``"foo/baz/bar.h"`` because the compiler
    searches ``fubar/include`` — so the anchors must be registered
    include-root relative. Per file, the evidence available is the
    conventional ``include`` segment: the chains of the workspace
    relative path are registered (flat and ``<pkg>/...`` layouts), and
    when an ``include`` segment is present, additionally the chains of
    everything below it (``foo/baz/bar.h``, ``foo/baz``, ``foo``).

    Quoted includes additionally resolve against the including file's
    directory (``"detail/base.h"`` matches the ``detail`` prefix; fmt's
    flat ``"core.h"`` matches the full path itself; single-segment
    spellings resolve file-relative in
    :meth:`CppAdapter.resolve_file_relative`). Header *stems* are not
    anchors: the gate matches whole path segments only.
    """
    del package_root
    parts = rel_path.split("/")
    chains = {"/".join(parts[:depth]) for depth in range(1, len(parts) + 1)}
    for index, segment in enumerate(parts):
      if segment == "include" and index < len(parts) - 1:
        tail = parts[index + 1:]
        chains.update("/".join(tail[:depth]) for depth in range(1, len(tail) + 1))
    return chains

  def include_candidates(self, raw_import, including_rel, include_dirs=()):
    """Ordered candidates for one include spelling (the ladder).

    Quoted form keeps its includer-directory resolution. Bracket
    form joins against each build-evidence include directory, in
    order: ``<generic/stage1/dependencies.h>`` under ``src/`` lands
    on ``src/generic/stage1/dependencies.h``. The gate checks these
    against its parse results; the first contained candidate that
    exists wins. Joins that escape the package (``..`` segments in
    the spelling) are dropped, never offered.
    """
    candidates = []
    resolved = CppAdapter.resolve_file_relative(raw_import, including_rel)
    if resolved:
      candidates.append(resolved)
    if raw_import.startswith("<") and raw_import.endswith(">"):
      body = raw_import[1:-1]
      if ".." not in body.split("/"):
        for directory in include_dirs:
          joined = f"{directory}/{body}" if directory else body
          if joined.startswith("../") or joined == "..":
            continue
          candidates.append(joined)
    return tuple(dict.fromkeys(candidates))

  @staticmethod
  def resolve_file_relative(raw_import, including_rel):
    """Resolve a bare include spelling against the including directory.

    The C preprocessor's quote form searches the including file's
    directory *first*, then the include path. The adapter records
    quoted includes stripped to their bare path, so a single-segment
    spelling (``exception_translation.h`` inside ``detail/class.h``)
    is file-relative and resolves to ``detail/exception_translation.h``
    — a path the gate's workspace-root anchor ladder can never match
    (its anchors are whole segments of workspace-relative paths).
    Bracket includes keep their ``<...>`` form and multi-segment
    quoted spellings (``detail/common.h``) are workspace-root wiring;
    neither is file-relative and both return ``None``.
    """
    if raw_import.startswith("<"):
      return None
    body = raw_import.replace("\\", "/")
    if not body or ".." in body.split("/") or "/" in body:
      return None
    directory = including_rel.rsplit("/", 1)[0] if "/" in including_rel else ""
    if not directory:
      return None
    return f"{directory}/{body}"

  @staticmethod
  def is_builtin_import(raw_import, roots, system_dirs=None):
    """Case 2: bracket include whose target exists under system dirs.

    The include search path is bracket-only (quoted form searches the
    including file's directory first), so quoted includes are never
    system — however similarly they name the same files. Existence is
    checked against ``system_dirs`` (the real toolchain probe from
    ``ClangBackend.system_include_dirs()``) at *every path depth*:
    whatever resolves under a real system dir is system — an
    ``<eigen3/Eigen/...>`` on a host where the distro installed Eigen
    into ``/usr/include/eigen3`` is case 2 by construction, and the
    registry ladder usually claims such known ecosystems even earlier.

    ``system_dirs=None`` falls back to the compiler-internal *name*
    set (:data:`_COMPILER_INTERNAL_DIRS`) — the no-toolchain
    degradation, matching the old behavior for compiler namespaces.
    """
    if not raw_import.startswith("<") or not roots:
      return False
    if not system_dirs:
      return roots[0] in _COMPILER_INTERNAL_DIRS
    for root in roots:
      for directory in system_dirs:
        if os.path.isdir(os.path.join(directory, root)):
          return True
    return False

  @staticmethod
  def lane_key(raw_import):
    """First non-empty root candidate, prefixed for include strings.

    Python verdict keys and lanes are bare dotted names; C++ lane keys
    carry the ``"cpp:"`` prefix (see the ``python:``/``cpp:`` verdict-key
    convention in the pipeline module docstring) so a single key space
    never confuses a header include with a same-named Python package.
    """
    roots = CppAdapter.import_roots(raw_import)
    for root in roots:
      if root:
        return f"cpp:{root}"
    return f"cpp:{raw_import}"

  @staticmethod
  def owns_lane_key(root):
    """Whether ``root`` is a ``"cpp:"``-prefixed lane key (see `lane_key`)."""
    return root.startswith("cpp:")

  @staticmethod
  def search_query(root, apis):
    """Websearch query for one unresolvable external dependency.

    ``root`` is the lane key (see :meth:`lane_key`), so the ``"cpp:"``
    prefix is stripped before the package name reaches the query —
    websearching a package named ``cpp:eigen3`` would find nothing.
    """
    lane_root = root[4:] if root.startswith("cpp:") else root
    return f"{lane_root} C++ library {' '.join(apis[:3])}".strip()

  @staticmethod
  def session_import_groups(raw_imports):
    """Split session spellings on the bracket form.

    Mirrors the structural scan's convention exactly: system
    includes keep their ``<...>`` spelling; every other spelling
    loses its first and last character (the quotes). The strip is
    unconditional on purpose — both paths must feed the gate
    identical raw strings, whatever the session recorded.
    """
    return {
        "cpp_system": [r for r in raw_imports if r.startswith("<")],
        "cpp_local": [r[1:-1] for r in raw_imports if not r.startswith("<")],
    }

  @staticmethod
  def interpretation(record, package):
    """Include chain derived from the defining header path.

    Implementation files never name a chain honestly — a ``.cc``
    symbol stays unknown rather than guessing its header.
    """
    del package
    coordinates = record.get("coordinates") or {}
    relative_path = coordinates.get("relative_path") or ""
    chain = CppAdapter._include_chain(relative_path)
    if chain is None:
      return None
    return {
        "kind": "include",
        "snippet": f"#include <{chain}>",
        "symbol_ref": chain,
        "origin": "derived",
    }

  @staticmethod
  def _include_chain(relative_path):
    """Include-root-relative chain for a defining path, or None.

    Headers under an `include/` segment or a leading `src/` name their
    own chain. Implementation files never name one honestly — a `.cc`
    symbol stays unknown rather than guessing its header. (Segment
    positions are checked, not substrings, so a directory literally
    named `myinclude/` never anchors a chain.)
    """
    if not relative_path:
      return None
    parts = [part for part in relative_path.split("/") if part]
    if not parts:
      return None
    headers = (".h", ".hpp", ".hh", ".hxx")
    if not relative_path.endswith(headers):
      return None
    for index, segment in enumerate(parts):
      if segment == "include" and index < len(parts) - 1:
        return "/".join(parts[index + 1:])
    if parts[0] == "src" and len(parts) > 1:
      return "/".join(parts[1:])
    return "/".join(parts)

  @staticmethod
  def search_api_query(root, api_name):
    """Targeted per-API query; strips the ``cpp:`` lane prefix.

    ``root`` is the lane key (see :meth:`lane_key`), so the ``"cpp:"``
    prefix is stripped before the package name reaches the query —
    websearching a package named ``cpp:eigen3`` would find nothing.
    """
    lane_root = root[4:] if root.startswith("cpp:") else root
    return f"{lane_root} C++ {api_name} reference documentation"


def merge_header_and_impl(parse_results):
  """Pair header declarations with out-of-line definitions.

  C++ convention splits a symbol across files: the class/inline
  declaration lives in ``shape.hpp``, the body in ``shape.cpp``. This
  function folds such pairs into a single ExtractedSymbol:

  * ``coordinates`` → the definition (the body fetch_symbol_source shows),
  * ``decl_coordinates`` → the header declaration,
  * ``leading_comments`` → the definition's own comments when present,
    else the header declaration's (documentation conventionally sits on
    the declaration, so the header comment usually wins by absence),
  * the class's own symbol keeps the header span (its declaration *is*
    its definition for discovery purposes).

  Pairing covers methods and free functions (both are declaration/
  definition-split callables). A definition pairs with a declaration
  only when exactly one declaration carries its qualified name —
  overloads share qualified names, and pairing the wrong overload's
  decl span/comments onto a definition would be worse than none.
  Unpaired body-less declarations (no definition in the package,
  ambiguous overload sets) survive as their own symbols.

  Args:
    parse_results: List of ParseResult, one per file, from CppAdapter.

  Returns:
    list[ExtractedSymbol]: Merged symbol list (order: input order,
    definition files first at package level; callers sort by symbol_id).
  """
  decl_candidates = {}  # qualified_name -> [declaration symbols]
  def_names = set()
  for result in parse_results:
    for symbol in result.symbols:
      if symbol.kind not in ("method", "function"):
        continue
      if symbol.has_body:
        def_names.add(symbol.qualified_name)
      else:
        decl_candidates.setdefault(symbol.qualified_name, []).append(symbol)
  # Unambiguous pairings only: qualified_name -> the single declaration.
  paired_decls = {}
  for name, candidates in decl_candidates.items():
    if len(candidates) == 1 and name in def_names:
      paired_decls[name] = candidates[0]
  paired_decl_ids = {id(decl) for decl in paired_decls.values()}
  merged_symbols = []
  for result in parse_results:
    kept = []
    for symbol in result.symbols:
      if id(symbol) in paired_decl_ids:
        continue  # the definition's record carries the merged form
      kept.append(symbol)
    merged_symbols.extend(kept)
  # Second pass: attach decl spans (and inherited comments) to the
  # surviving definitions.
  final = []
  for symbol in merged_symbols:
    if symbol.kind in ("method", "function") and symbol.has_body:
      decl = paired_decls.get(symbol.qualified_name)
      if decl is not None:
        comments = symbol.leading_comments or decl.leading_comments
        symbol = symbol._replace_cooked(
            decl_coordinates=(decl.relative_path, decl.start_line, decl.end_line),
            leading_comments=comments,
        )
    final.append(symbol)
  return final
