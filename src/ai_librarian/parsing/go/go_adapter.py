"""Language adapter for Go sources (``.go``).

Extraction runs exclusively through the go/types session in
``go_session`` (one whole-module semantic pass per batch, dispatched by
``parsing.worker``'s ``backend="go"`` branch); there is no per-file
structural fallback — Go's name resolution needs the real type-checker
(mirrors the Java wiring's decision: no honest evidence from spelling
alone).

Symbols: functions, methods (qualified ``Recv.Method`` via the
receiver's declaring type), types (struct, interface, alias, defined),
and interface methods — the Java granularity (types/methods, no
vars/consts/fields). Call edges are *resolved*: the extractor's
type-checked ``types.Info`` gives every call its declaring package, so
callees arrive as definitive ``<import-path>::<Name>`` spellings
(embedded-method promotion, dot-imports, generic instantiation, and
build-tag selection included). Builtins (``len``, ``append``) and type
conversions never reach an edge.

Naming model

  * qualified names are the package's import path prefix plus the
    symbol name — ``github.com/org/repo/util::Greet`` style
    ``/``-joined paths with ``::`` separating package from symbol;
  * methods are qualified through their receiver type
    (``...pkg::Config.Run``), mirroring call sites: Go reaches a
    method through the type, not the file.

Imports flatten to the written module path verbatim (case-sensitive —
Go paths are). The resolution ladder gets widening prefixes
longest-first; stdlib detection keys on Go's standard-library package
set; intra-package wiring resolves against the module's own directory
tree (``import_roots`` prefix rung), no file-relative grammar exists.
"""

import hashlib
import json
import os

from ai_librarian.models import CallEdge, ExtractedSymbol, ModuleImports
from ai_librarian.parsing.base import (
    LanguageAdapter,
    ModuleHeader,
    ParseResult,
)
from ai_librarian.parsing.go.gomod import go_dependency_names, go_module_path
from ai_librarian.parsing.proto import ParseRequest

__all__ = ["GoAdapter", "GO_BUILTIN_ROOTS"]

#: Packages shipped with the Go toolchain and importable without a
#: ``require`` entry. The canonical stdlib set for the current stable
#: line; curated like every other ecosystem allowlist.
GO_BUILTIN_ROOTS = frozenset((
    "archive",
    "bufio",
    "bytes",
    "cmp",
    "compress",
    "container",
    "context",
    "crypto",
    "database",
    "debug",
    "embed",
    "encoding",
    "errors",
    "expvar",
    "flag",
    "fmt",
    "go",
    "hash",
    "html",
    "image",
    "index",
    "io",
    "iter",
    "log",
    "maps",
    "math",
    "mime",
    "net",
    "os",
    "path",
    "plugin",
    "reflect",
    "regexp",
    "runtime",
    "slices",
    "sort",
    "strconv",
    "strings",
    "structs",
    "sync",
    "syscall",
    "testing",
    "text",
    "time",
    "unicode",
    "unique",
    "unsafe",
))

# Symbol kinds that anchor a type lane (methods attach to these).
_TYPE_KINDS = ("struct", "interface", "class")

#: The extractor's kind vocabulary mapped onto ExtractedSymbol's:
#: Go ``type X struct{}``/``interface{}`` map to struct/interface;
#: every other declared type (defined, alias, generic) is a ``class``
#: surface (Java parity: one kind row per declared type).
_KIND_MAP = {
    "struct": "struct",
    "interface": "interface",
    "type": "class",
    "alias": "class",
}


class GoAdapter(LanguageAdapter):
  """go/types extractor; see module docstring for semantics."""

  LANGUAGE_NAME = "go"
  EXTENSIONS = (".go",)
  #: ModuleImports group key for this language's raw import spellings.
  IMPORT_GROUPS = ("go",)
  MANIFEST_KINDS = ("go_mod",)
  BUILTIN_ROOTS = GO_BUILTIN_ROOTS
  #: Worker-backed session: the go/types extractor child, dispatched
  #: by ``parsing.worker``'s ``backend="go"`` branch.
  WORKER_KIND = "go"

  def __init__(self, package_root, parse_ctx=None):
    super().__init__(package_root, parse_ctx)
    self._module_path = go_module_path(package_root)
    self._deps = go_dependency_names(package_root)

  def lane_key(self):
    """``go:<last element of the module path>`` (directory fallback)."""
    name = self._module_path
    if name:
      name = name.rsplit("/", 1)[-1]
    else:
      name = os.path.basename(self.package_root)
    return f"go:{name}"

  @staticmethod
  def owns_lane_key(key):
    """Whether ``key`` is this lane's namespace (prefix-owned).

    Class-level hook (the lane decoder consults every registered
    adapter class), so no instance binding. ``go:`` never collides
    with Python's dotted bare roots.
    """
    return isinstance(key, str) and key.startswith("go:")

  @staticmethod
  def is_builtin_import(raw_import, roots, system_dirs=None):
    """Whether one import path names a standard-library package.

    Only the first path segment is consulted: ``net/http`` and ``net``
    both root at ``net``. Relative imports (``./x``, ``../x``) are
    lane-internal by construction, never builtins.
    """
    del system_dirs
    head = raw_import.split("/")[0]
    if head in (".", ".."):
      return False
    return head in GoAdapter.BUILTIN_ROOTS or bool(
        roots) and roots[0] in GoAdapter.BUILTIN_ROOTS

  @staticmethod
  def import_roots(raw_import):
    """Ladder anchors for one import path.

    Widening prefixes, longest first (``net/http/httputil`` →
    ``net/http/httputil``, ``net/http``, ``net``): an import path names
    a package prefix plus the package directory, and the gate's local
    ladder matches at whichever prefix the workspace actually contains.
    Verbatim, case-sensitive — Go import paths are.
    """
    parts = [p for p in raw_import.split("/") if p]
    return tuple("/".join(parts[:i]) for i in range(len(parts), 0, -1))

  @staticmethod
  def normalize_root(root):
    """Verbatim (Go import paths are case-sensitive; no lowering)."""
    return root

  def detect_import_roots(self, package_root):
    """Detect the package's importable root: its own module path.

    Evidence (manifest provenance, like the JS ``package.json`` name):
    the ``module`` line of go.mod is what
    ``import "github.com/org/repo/util"`` spellings from dependent
    packages resolve against. Without a manifest the directory name
    derives the root (``"derived"``). No source-tree scan: a Go module
    exports exactly one root — itself.
    """
    module = go_module_path(package_root)
    if module:
      return ((module,), "manifest")
    return ((os.path.basename(package_root),), "derived")

  def module_prefix(self, file_path):
    """Import-path prefix for one file: module path + directory parts.

    ``util/greet.go`` in a module ``github.com/org/repo`` prefixes
    ``github.com/org/repo/util``; files at the module root prefix the
    module path itself. Without a go.mod the directory name stands in
    (single-package snapshot layout).
    """
    directory = os.path.dirname(file_path.replace(os.sep, "/"))
    if self._module_path:
      base = self._module_path
    else:
      base = os.path.basename(self.package_root)
    if not directory or directory == ".":
      return base
    return f"{base}/{directory}"

  def local_module_names(self, rel_path, package_root):
    """Import-path anchors one ``.go`` file contributes (gate ladder).

    The file's own import-path prefix (module path + its directory
    parts, ``util/greet.go`` in module ``demo-go`` → ``demo-go/util``)
    plus every ancestor chain (``demo-go``) — the same widening the
    Go import ladder uses in reverse: a sibling file's
    ``import "demo-go/util"`` matches at the declared anchor.
    Rootless single-package snapshots (no go.mod) contribute the
    directory name the same way ``module_prefix`` derives one.
    """
    del package_root
    prefix = self.module_prefix(rel_path)
    if not prefix:
      return ()
    segments = prefix.split("/")
    anchors = []
    for depth in range(len(segments), 0, -1):
      anchors.append("/".join(segments[:depth]))
    return tuple(anchors)

  def include_candidates(self, raw_import, including_rel, include_dirs):
    """No include-dir grammar: Go imports resolve by path prefix only.

    The widening-prefix ladder (``import_roots``) applies; nothing is
    returned here so import paths are never misread as file paths.
    """
    del raw_import, including_rel, include_dirs
    return ()

  def resolve_file_relative(self, raw_import, including_rel):
    """No file-relative grammar: Go has no relative import form."""
    del raw_import, including_rel
    return None

  def session_import_groups(self, raw_imports):
    """Raw spellings under the single ``go`` group.

    The session records each import's module path verbatim in one
    group; the gate sees identical strings from either path.
    """
    return {"go": list(raw_imports)}

  @staticmethod
  def search_query(root, apis):
    """Websearch query for one unresolvable external dependency.

    Args:
      root: Lane key (``go:<name>``).
      apis: First few API names used from the module, verbatim.

    Returns:
      str: ``"{root} go module {apis} reference documentation"`` —
    naming the language disambiguates generic package names the way
    the other adapters' queries do.
    """
    used = " ".join(list(apis)[:3])
    return f"{root} go module {used} reference documentation"

  @staticmethod
  def search_api_query(root, api_name):
    """Targeted websearch query for one used API of a root.

    Per-API lane query shape: ``"{root} go {api} reference
    documentation"`` — one API per search so the top hit documents
    that API, not the module at large.
    """
    return f"{root} go {api_name} reference documentation"

  @staticmethod
  def interpretation(record, package):
    """Import snippet derived from the symbol's qualified name.

    The dotted-prefix path of the qualified name becomes a Go import
    (``import "github.com/org/repo/util"``); the leaf symbol is the
    reference. Root-level symbols import the module itself.
    """
    qualified_name = record.get("qualified_name") or ""
    if "::" not in qualified_name:
      return None
    package_path, _, leaf = qualified_name.rpartition("::")
    if not package_path:
      return None
    return {
        "kind": "go",
        "snippet": f'import "{package_path}"',
        "symbol_ref": f"{package_path}.{leaf}",
        "origin": "local",
    }

  def parse(self, files):
    """Batch parse: one whole-module semantic pass via the worker.

    Worker-backed (``WORKER_KIND = "go"``); the extractor reads
    sources from disk itself under ``package_root`` — no texts on the
    wire. A failed worker reply is a hard batch failure: no honest
    evidence survives a broken child, per the proto contract.
    """
    if not files:
      return {}
    request = ParseRequest(
        package_root=self.package_root,
        files=tuple(files),
        backend="go",
    )
    reply = self.parse_ctx.run_parse(request)
    if reply.failure is not None:
      from ai_librarian.parsing.base import ParseError
      raise ParseError(f"go worker failed: {reply.failure.reason}: "
                       f"{reply.failure.detail}")
    outcome = reply.outcome
    results = {}
    symbols_by_path = {}
    for payload in outcome.symbols:
      symbols_by_path.setdefault(payload["path"], []).append(payload)
    # Coverage is child-stated via the extractor's per-file records,
    # never inferred from record presence: a file that declares only
    # package-level vars (no symbol under the vocabulary) or that the
    # toolchain itself build-tag-excludes is verified-empty evidence,
    # not a parse failure. A file with NO file record was never seen
    # by the child — that remains a hard gap.
    file_status = outcome.file_status_by_path or {}
    seen_paths = (set(symbols_by_path) | set(outcome.imports_by_file) |
                  set(file_status))
    for rel in files:
      if rel not in seen_paths:
        results[rel] = None  # child never saw this file: real gap
        continue
      status = file_status.get(rel)
      verified_empty = status is not None and status.reason in ("build-tag-excluded",
                                                                "symbol-free",
                                                                "selection-unknown")
      results[rel] = self._shape_file(rel,
                                      symbols_by_path.get(rel, ()),
                                      outcome,
                                      verified_empty=verified_empty)
    return results

  def _shape_file(self, rel, payloads, outcome, verified_empty=False):
    """Convert one file's NDJSON symbol payloads into ParseResult.

    ``verified_empty`` propagates the child's per-file verdict for
    files it processed but that legitimately declare nothing the
    symbol vocabulary models (or that the toolchain excluded); the
    stage consults it before flagging parse degradation.
    """
    # The qualified name is the file's import-path prefix (module path
    # + directory parts) plus the extractor's bare symbol name — the
    # adapter owns the naming model; the extractor owns the syntax.
    prefix = self.module_prefix(rel)
    # Type ids first, so methods can reference their parent.
    type_ids = {}
    for payload in payloads:
      if payload["kind"] in _TYPE_KINDS:
        type_ids[payload["name"]] = ExtractedSymbol.make_symbol_id(
            package_id="", qualified_name=f"{prefix}::{payload['name']}")
    symbols = []
    for payload in payloads:
      kind = _KIND_MAP.get(payload["kind"], payload["kind"])
      name = payload["name"]
      qualified = f"{prefix}::{name}" if prefix else name
      parent = None
      if kind == "method":
        parent = type_ids.get(name.rsplit(".", 1)[0])
      sig = payload.get("sig") or ""
      doc = payload.get("doc") or ""
      # ast_hash: content hash over the stable identity tuple. The
      # type-checker does not hand back a serialization, so the hash
      # covers the fields that would change on a token-level edit.
      ast_hash = hashlib.sha256(
          json.dumps([kind, name, sig, doc],
                     sort_keys=True).encode("utf-8")).hexdigest()
      symbols.append(
          ExtractedSymbol(
              symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                       qualified_name=qualified),
              kind="function" if kind == "method" else kind,
              qualified_name=qualified,
              signature=sig,
              relative_path=rel,
              start_line=payload.get("start", 1),
              end_line=payload.get("end", payload.get("start", 1)),
              ast_hash=ast_hash,
              docstring=doc,
              leading_comments="",
              parent_symbol_id=parent,
              calls=tuple(
                  CallEdge(callee_name=edge["callee"],
                           call_kind=edge.get("call_kind") or "plain")
                  for edge in payload.get("calls", ())),
              has_body=True,
          ))
    imports = outcome.imports_by_file.get(rel) or []
    header_lines = tuple(f'import "{imp}"' for imp in imports)
    return ParseResult(
        symbols=symbols,
        module_imports=ModuleImports.build(imports={"go": tuple(imports)}),
        module_header=ModuleHeader(import_lines=header_lines),
        backend=outcome.backend,
        verified_empty=verified_empty,
    )
