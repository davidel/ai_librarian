"""Language adapter for Java sources (``.java``).

Extraction runs exclusively through the JDK Compiler Tree API session
in ``java_session`` (one whole-package semantic pass per batch,
dispatched by ``parsing.worker``'s ``backend="java"`` branch); there
is no per-file structural fallback — Java's name resolution needs the
real compiler (see docs/JAVA_OP_IN.md, decision D3).

Symbols: top-level and nested types (class/record/interface/enum),
their methods (constructors renamed ``Owner.ownerShort``). Record
components and enum constants are skipped (data, not searchable
surface — the type's signature already names them).

Call edges: resolved callees only. The extractor's NDJSON already
dropped builtin-owner noise (implicit ``super()``, ``Object``
methods), so every emitted edge is a real, nameable target.

Imports: one ``java`` group per file, raw dotted spellings; ``static``
imports fold the ``static `` keyword into the spelling so the gate's
ladder sees the written form.

Deferred fast-follows (no tracking issue yet):
* Maven/Gradle ``-classpath`` threading for better cross-library
  call edges (needs dependency parsing) and manifest-based import
  root provenance (v1 uses ``"observed"`` from package decls).
* ``JavaProfile`` known-modules enrichment (review-gated).
* Warm JVM pool if per-package boot cost shows up in profiles.
"""

import hashlib
import json
import os

from ai_librarian.models import CallEdge, ExtractedSymbol, ModuleImports
from ai_librarian.parsing.base import LanguageAdapter, ModuleHeader, ParseResult
from ai_librarian.parsing.proto import ParseRequest

_BACKEND = "javac-compiler-tree"


def _package_decl(abs_path):
  """First ``package ...;`` declaration in one file, or "" when absent.

  Reads only the first 4 KiB — package declarations are the first
  statement; anything past that is not worth scanning.
  """
  try:
    with open(abs_path, encoding="utf-8", errors="replace") as handle:
      head = handle.read(4096)
  except OSError:
    return ""
  for line in head.splitlines():
    stripped = line.strip()
    if stripped.startswith("package ") and stripped.endswith(";"):
      return stripped[len("package "):-1].strip()
    stopper = ("import ", "public ", "class ", "interface ", "record ", "enum ", "@")
    if any(stripped.startswith(s) for s in stopper):
      break
  return ""


#: Owners whose edges are toolchain noise, mirrored from the extractor
#: (kept here for the adapter-side ``is_builtin_import`` verdict).
_BUILTIN_PREFIXES = ("java.", "javax.", "jdk.", "com.sun.", "sun.")


class JavaAdapter(LanguageAdapter):
  """JDK Compiler Tree API extractor; see module docstring."""

  LANGUAGE_NAME = "java"
  EXTENSIONS = (".java",)
  #: ModuleImports group key for this language's raw import spellings.
  IMPORT_GROUPS = ("java",)
  WORKER_KIND = "java"
  MANIFEST_KINDS = ("pom_xml", "gradle")
  BUILTIN_ROOTS = _BUILTIN_PREFIXES

  def parse(self, files):
    """Batch parse: one whole-package semantic pass through the worker.

    The caller hands over the package's ``.java`` file list; the
    spawned child builds its own extractor (compiling it on first
    use) and returns plain-data NDJSON records, which this method
    shapes into ``ExtractedSymbol``/``CallEdge`` records per file.

    Args:
      files: Package-root-relative paths, in walk order.

    Returns:
      dict[str, ParseResult | None]: one entry per input path.
      ``None`` marks a file the adapter could not parse (the caller
      records a parse exception; the run continues).
    """
    if not files:
      return {}
    request = ParseRequest(
        package_root=self.package_root,
        files=tuple(files),
        backend="java",
    )
    reply = self.parse_ctx.run_parse(request)
    if reply.failure is not None:
      # A failed worker reply is a hard batch failure: no honest
      # evidence survives a broken child, per the proto contract.
      from ai_librarian.parsing.base import ParseError
      raise ParseError(f"java worker failed: {reply.failure.reason}: "
                       f"{reply.failure.detail}")
    outcome = reply.outcome
    results = {}
    symbols_by_path = {}
    for payload in outcome.symbols:
      symbols_by_path.setdefault(payload["path"], []).append(payload)
    packages_by_file = outcome.packages_by_file or {}
    for rel in files:
      payloads = symbols_by_path.get(rel, [])
      imports = outcome.imports_by_file.get(rel, [])
      declared_package = packages_by_file.get(rel, "")
      # A file with no symbols and no imports still carries evidence
      # when it declares a package: package-info.java exists exactly
      # to carry package-level annotations/docs, and module-info.java
      # declares a module (no package name — its empty declaration is
      # itself the evidence javac parsed it cleanly). Dropping them
      # would flag the run as a parse failure for files javac parsed.
      is_module_info = rel.rsplit("/", 1)[-1] == "module-info.java"
      if not payloads and not imports and not declared_package \
          and not is_module_info:
        results[rel] = None  # soft failure: no evidence recovered
        continue
      symbols = self._shape_symbols(payloads, rel)
      # Static imports fold the keyword into the spelling so the gate's
      # ladder sees the written form.
      spellings = [("static " + imp["raw"] if imp.get("is_static") else imp["raw"])
                   for imp in imports]
      header = ModuleHeader(
          import_lines=spellings,
          bindings=[],
          constants=[],
      )
      results[rel] = ParseResult(
          symbols=symbols,
          module_imports=ModuleImports.build(
              imports=self.session_import_groups(spellings)),
          module_header=header,
          backend=_BACKEND,
      )
    return results

  def _shape_symbols(self, payloads, rel):
    """Convert one file's NDJSON symbol payloads into ExtractedSymbols."""
    # Type ids first, so methods can reference their parent.
    type_ids = {}
    for payload in payloads:
      if payload["kind"] in ("class", "struct", "interface"):
        type_ids[payload["name"]] = ExtractedSymbol.make_symbol_id(
            package_id="", qualified_name=payload["name"])
    symbols = []
    for payload in payloads:
      kind = payload["kind"]
      name = payload["name"]
      parent = None
      if kind == "method":
        parent = type_ids.get(name.rsplit(".", 1)[0])
      sig = payload.get("sig") or ""
      doc = payload.get("doc") or ""
      # ast_hash: content hash over the stable identity tuple. javac
      # does not hand back a serialization, so the hash covers the
      # fields that would change on a token-level edit.
      ast_hash = hashlib.sha256(
          json.dumps([kind, name, sig, doc],
                     sort_keys=True).encode("utf-8")).hexdigest()
      symbols.append(
          ExtractedSymbol(
              symbol_id=ExtractedSymbol.make_symbol_id(package_id="",
                                                       qualified_name=name),
              kind=kind,
              qualified_name=name,
              signature=sig,
              relative_path=rel,
              start_line=payload.get("start", 1),
              end_line=payload.get("end", payload.get("start", 1)),
              ast_hash=ast_hash,
              docstring=doc,
              parent_symbol_id=parent,
              calls=tuple(
                  CallEdge(callee_name=edge["callee"],
                           call_kind=(
                               "class" if edge.get("kind") == "ctor" else "plain"),
                           resolved_target=None) for edge in payload.get("calls", ())),
              has_body=True,
          ))
    return symbols

  @staticmethod
  def detect_import_roots(package_root):
    """Java's importable roots: the package declaration namespace.

    No manifest file carries a single canonical root the way Cargo
    or package.json do: every source file declares its own package,
    and the importable roots are the shared first segments across
    all declarations. Provenance is ``"observed"`` (from actual
    source evidence, not a manifest). When no Java sources exist
    the adapter reports ``"unknown"``.

    Args:
      package_root: Absolute existing directory.

    Returns:
      tuple[tuple[str, ...], str]: ``(roots, origin)``.
    """
    roots = set()
    for dirpath, _dirnames, filenames in os.walk(package_root):
      for filename in filenames:
        if not filename.endswith(".java"):
          continue
        declared = _package_decl(os.path.join(dirpath, filename))
        if declared:
          roots.add(declared.split(".")[0])
    if not roots:
      return (), "unknown"
    return tuple(sorted(roots)), "observed"

  @staticmethod
  def import_roots(raw_import):
    """Ladder anchors for one dotted import, longest prefix first.

    Static imports arrive with the ``static`` keyword folded into the
    spelling (``static java.util.Map.entry``); the keyword is not part
    of the dotted namespace, so it is stripped before prefixing.

    ``java.util.List`` -> ``("java.util.List", "java.util", "java")``:
    the gate's local ladder matches at whichever anchor a sibling
    module actually exports; external names match at the deepest
    prefix that is a registered local root.

    Args:
      raw_import: The written dotted spelling.

    Returns:
      tuple[str, ...]: Prefixes, longest first.
    """
    spelling = raw_import
    if spelling.startswith("static "):
      spelling = spelling[len("static "):]
    segments = [s for s in spelling.split(".") if s]
    return tuple(".".join(segments[:depth]) for depth in range(len(segments), 0, -1))

  @staticmethod
  def is_builtin_import(raw_import, roots, system_dirs=None):
    """Whether one import names the JDK runtime (no ladder needed).

    Args:
      raw_import: The written dotted spelling.
      roots: The package's local roots (unused — builtin-ness is a
        property of the spelling alone).
      system_dirs: Unused (Java has no system include concept).

    Returns:
      bool: True when the spelling's first two segments name a JDK
      runtime root (``java.``/``javax.``/``jdk.``/``com.sun.``).
    """
    del roots, system_dirs
    spelling = raw_import
    if spelling.startswith("static "):
      spelling = spelling[len("static "):]
    return any(spelling.startswith(prefix) for prefix in _BUILTIN_PREFIXES)

  def local_module_names(self, rel_path, package_root):
    """Names one file contributes: its declared package chain.

    ``com/acme/demo/Payment.java`` declaring ``package com.acme.demo``
    contributes ``com.acme.demo`` (and its prefixes) as importable
    names — the gate can match imports against the file's own
    package chain without reading any other file.

    Args:
      rel_path: Workspace-relative path of the file.
      package_root: Package manifest name (accepted for interface
        parity; the instance is already bound to the on-disk root).

    Returns:
      tuple[str, ...]: Declared package dotted chain, longest first;
      empty when the file has no package declaration.
    """
    del package_root
    declared = _package_decl(os.path.join(self.package_root, rel_path))
    if not declared:
      return ()
    segments = declared.split(".")
    return tuple(".".join(segments[:depth]) for depth in range(len(segments), 0, -1))

  def session_import_groups(self, raw_imports):
    """Raw spellings under the single ``java`` group.

    ``static`` imports arrive with the keyword already folded into
    the spelling (``static java.util.Map.entry``) — grouping is
    per-language only, no further split.
    """
    return {"java": list(raw_imports)}

  @staticmethod
  def interpretation(record, package):
    """Import snippet derived from the symbol's package chain.

    Args:
      record: The symbol payload dict from the index.
      package: The owning package payload dict.

    Returns:
      dict | None: ``{"kind": "java", "snippet": "import ...;"}`` or
      ``None`` when no honest snippet can be derived.
    """
    del package
    coordinates = record.get("coordinates") or {}
    relative_path = coordinates.get("relative_path") or ""
    if not relative_path:
      return None
    declared = _package_decl(os.path.join(os.getcwd(), relative_path))
    if not declared:
      return None
    qualified_name = record.get("qualified_name") or ""
    return {
        "kind": "java",
        "snippet": f"import {declared}.{qualified_name.rsplit('.', 1)[-1]};",
        "symbol_ref": f"{declared}.{qualified_name.rsplit('.', 1)[-1]}",
        "origin": "local",
    }
