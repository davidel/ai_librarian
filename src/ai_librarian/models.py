"""Shared data contracts.

Read-only record-like values are `collections.namedtuple` instances,
constructed with keyword arguments. Every contract exposes explicit
`to_dict()` / `from_dict()` serialization with strict runtime checks
where data crosses process or storage boundaries.

These contracts are the *schema* of ai_librarian's data flow. Every
stage produces/consumes them:

  InstallSpec            -> LLM-generated install instructions
                              (source_loader -> pipeline persist)
  PackageRecord          -> one row in `packages` table
                              (source_loader -> pipeline persist)
  ExtractedSymbol        -> one row in `symbols` table + kv_symbol blob
                              (pipeline parse stage -> pipeline persist)
  ModuleImports          -> classified import roots per source file
                              (pipeline gate stage -> import classification)
  CallEdge               -> caller->callee dependency edge
                              (pipeline persist -> symbol_dependencies)
  SourceCoordinate       -> file:line span for a symbol
                              (fetch-source -> agent-visible source link)
  SymbolMetadata         -> search result envelope
                              (query engine -> CLI/MCP output)
  DynamicCall            -> runtime call evidence (optional, future)

All contracts are immutable (namedtuple) and validate their fields at
construction time. `to_dict()`/`from_dict()` cross the JSON boundary
when writing to / reading from the SQLite store, so the on-disk format
is self-describing and versionable.
"""

import hashlib
import json
from collections import namedtuple

__all__ = [
    "CallEdge",
    "DynamicCall",
    "disambiguate_overloads",
    "ExtractedSymbol",
    "InstallSpec",
    "ModuleImports",
    "PackageRecord",
    "SourceCoordinate",
    "SymbolMetadata",
]


def _freeze_jsonish(value):
  """Return a hash-stable, JSON-comparable representation of a value."""
  if isinstance(value, dict):
    return tuple(sorted((k, _freeze_jsonish(v)) for k, v in value.items()))
  if isinstance(value, (list, tuple)):
    return tuple(_freeze_jsonish(v) for v in value)
  return value


def _require_tuple_span(name, value):
  """Validate a ``(relative_path, start_line, end_line)`` triple."""
  if (not isinstance(value, tuple) or len(value) != 3 or
      not isinstance(value[0], str) or not isinstance(value[1], int) or
      not isinstance(value[2], int) or value[1] < 1 or value[2] < value[1]):
    raise TypeError(f"Field {name} must be a (str, int, int) 1-based span tuple")


def _validate_string_list(name, value):
  """Validate `value` as a list of str, normalizing None to [].

  Args:
    name: field name used in error messages.
    value: the value to validate, or None to return [].

  Returns:
    A list of str (copy of the input if already a list).
  """
  if value is None:
    return []
  if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
    raise TypeError(f"Field {name} must be a list of str")
  return list(value)


def _require_type(name, value, expected, allow_none=False):
  """Type-check `value` against `expected`, returning None if allowed.

  Args:
    name: field name used in error messages.
    value: the value to validate.
    expected: the expected type or tuple of types.
    allow_none: if True, None is accepted and returned as-is.

  Returns:
    `value` if valid (or None when allow_none and value is None).

  Raises:
    TypeError: if `value` is not of `expected` type.
  """
  if value is None and allow_none:
    return None
  if not isinstance(value, expected):
    raise TypeError(f"Field {name} must be {expected}, got {type(value)}")
  return value


InstallSpecBase = namedtuple(
    "InstallSpecBase",
    [
        "method",
        "commands",
        "import_snippet",
        "prerequisites",
        "verification",
        "derived_from",
    ],
)
InstallSpecBase.__new__.__defaults__ = ("", None, "")

PackageRecordBase = namedtuple(
    "PackageRecordBase",
    [
        "package_id",
        "name",
        "version",
        "language",
        "origin_type",
        "repo_url",
        "root_folder_name",
        "repo_subpath",
        "install_spec",
    ],
)
PackageRecordBase.__new__.__defaults__ = ("", None, None)

SourceCoordinateBase = namedtuple(
    "SourceCoordinateBase",
    [
        "package_id",
        "version",
        "relative_path",
        "start_line",
        "end_line",
        "ast_hash",
    ],
)
SourceCoordinateBase.__new__.__defaults__ = (1, 1, "")

SymbolMetadataBase = namedtuple(
    "SymbolMetadataBase",
    [
        "symbol_id",
        "package_id",
        "parent_symbol_id",
        "kind",
        "qualified_name",
        "signature",
        "summary",
        "parameters_desc",
        "install_spec",
        "coordinates",
        "decl_coordinates",
        "source_snapshot",
    ],
)
SymbolMetadataBase.__new__.__defaults__ = (None, None)


class InstallSpec(InstallSpecBase):
  """How a coding agent installs and imports the owning library."""

  METHODS = (
      "pip",
      "cmake_fetchcontent",
      "apt",
      "conan",
      "vcpkg",
      "custom",
  )

  def __new__(
      cls,
      method,
      commands,
      import_snippet,
      prerequisites=None,
      verification="unverified",
      derived_from=None,
  ):
    if method not in cls.METHODS:
      raise ValueError(f"InstallSpec.method must be one of {cls.METHODS!r}")
    self = super().__new__(
        cls,
        method=method,
        commands=_validate_string_list("commands", commands),
        import_snippet=import_snippet,
        prerequisites=_validate_string_list("prerequisites", prerequisites),
        verification=verification,
        derived_from=derived_from,
    )
    return self

  def to_dict(self):
    """Serialize InstallSpec to a plain dict."""
    return dict(self._asdict())

  @classmethod
  def from_dict(cls, raw):
    """Deserialize InstallSpec from a plain dict."""
    if not isinstance(raw, dict):
      raise TypeError("InstallSpec.from_dict expects a dict")
    return cls(**raw)


def _language_tags():
  """Adapter-declared language tags, imported lazily.

  ``models`` is imported by nearly everything; ``parsing`` (tree-sitter,
  libclang) must stay off its import path — the registry is read only
  when a `PackageRecord` is constructed or validated.
  """
  from ai_librarian.parsing.base import languages

  return languages()


class PackageRecord(PackageRecordBase):
  """Package identity, origin, and portable path anchors."""

  ORIGIN_TYPES = ("local", "github", "git_url")
  LANGUAGES = ("python", "cpp")

  def _check_language(self, language):
    """Validate `language` against registered language tags."""
    tags = _language_tags()
    if tags and language not in tags:
      raise ValueError(f"PackageRecord.language must be one of {tags!r}; "
                       f"got {language!r}")

  def __new__(
      cls,
      package_id,
      name,
      version,
      language,
      origin_type,
      root_folder_name,
      repo_url=None,
      repo_subpath="",
      install_spec=None,
  ):
    """Create a portable package identity record.

    Args:
      package_id: Stable ``{protocol}:{relative_path}`` id.
      name: Human-readable package name.
      version: Resolved version string.
      language: One of the registered language tags.
      origin_type: One of ORIGIN_TYPES.
      root_folder_name: Directory name at the package root.
      repo_url: Normalized remote URL (None for local packages).
      repo_subpath: Subpath within the repo (default "").
      install_spec: Resolved InstallSpec or None.
    """
    if origin_type not in cls.ORIGIN_TYPES:
      raise ValueError(f"PackageRecord.origin_type must be one of {cls.ORIGIN_TYPES!r}")
    cls._check_language(cls, language)
    self = super().__new__(
        cls,
        package_id=package_id,
        name=name,
        version=version,
        language=language,
        origin_type=origin_type,
        repo_url=repo_url,
        root_folder_name=root_folder_name,
        repo_subpath=repo_subpath,
        install_spec=install_spec,
    )
    return self

  def to_dict(self):
    """Serialize PackageRecord to a plain dict."""
    raw = dict(self._asdict())
    if raw["install_spec"] is not None:
      raw["install_spec"] = raw["install_spec"].to_dict()
    return raw

  @classmethod
  def from_dict(cls, raw):
    """Deserialize PackageRecord from a plain dict."""
    if not isinstance(raw, dict):
      raise TypeError("PackageRecord.from_dict expects a dict")
    raw = dict(raw)
    spec = raw.get("install_spec")
    if isinstance(spec, dict):
      raw["install_spec"] = InstallSpec.from_dict(spec)
    return cls(**raw)


class SourceCoordinate(SourceCoordinateBase):
  """Portable file+line location of a symbol definition."""

  def __new__(cls, package_id, version, relative_path, start_line, end_line, ast_hash):
    for name in ("package_id", "version", "relative_path", "ast_hash"):
      _require_type(name, locals()[name], str)
    for name in ("start_line", "end_line"):
      _require_type(name, locals()[name], int)
    if start_line < 1 or end_line < start_line:
      raise ValueError(f"Invalid line range {start_line}..{end_line}")
    if relative_path.startswith("/") or ".." in relative_path.split("/"):
      raise ValueError("The relative_path must be package-root-relative")
    return super().__new__(cls, package_id, version, relative_path, start_line,
                           end_line, ast_hash)

  def to_dict(self):
    return dict(self._asdict())

  @classmethod
  def from_dict(cls, raw):
    if not isinstance(raw, dict):
      raise TypeError("SourceCoordinate.from_dict expects a dict")
    return cls(**raw)


class SymbolMetadata(SymbolMetadataBase):
  """The core searchable unit stored in the index."""

  KINDS = ("function", "method", "class", "struct", "global")

  def __new__(
      cls,
      symbol_id,
      package_id,
      kind,
      qualified_name,
      signature,
      summary,
      coordinates,
      parent_symbol_id=None,
      parameters_desc=None,
      install_spec=None,
      decl_coordinates=None,
      source_snapshot=None,
      max_summary_chars=300,
  ):
    if kind not in cls.KINDS:
      raise ValueError(f"SymbolMetadata.kind must be one of {cls.KINDS!r}")
    if kind == "method" and not parent_symbol_id:
      raise ValueError("Kind 'method' requires parent_symbol_id")
    if len(summary) > max_summary_chars:
      raise ValueError(f"The summary must be <= {max_summary_chars} characters")
    self = super().__new__(
        cls,
        symbol_id=symbol_id,
        package_id=package_id,
        parent_symbol_id=parent_symbol_id,
        kind=kind,
        qualified_name=qualified_name,
        signature=signature,
        summary=summary,
        parameters_desc=dict(parameters_desc or {}),
        install_spec=install_spec,
        coordinates=coordinates,
        decl_coordinates=decl_coordinates,
        source_snapshot=source_snapshot,
    )
    return self

  def __getnewargs__(self):
    # Same pickle-reconstruction contract as CallEdge.__getnewargs__:
    # emit values in __new__'s parameter order, which differs from the
    # namedtuple field order. (max_summary_chars keeps its default.)
    return (self.symbol_id, self.package_id, self.kind, self.qualified_name,
            self.signature, self.summary, self.coordinates, self.parent_symbol_id,
            self.parameters_desc, self.install_spec, self.decl_coordinates,
            self.source_snapshot)

  @staticmethod
  def make_symbol_id(package_id, qualified_name):
    return f"{package_id}::{qualified_name}"

  def to_dict(self):
    raw = dict(self._asdict())
    for key in ("coordinates", "decl_coordinates"):
      if raw[key] is not None:
        raw[key] = raw[key].to_dict()
    if raw["install_spec"] is not None:
      raw["install_spec"] = raw["install_spec"].to_dict()
    return raw

  @classmethod
  def from_dict(cls, raw):
    if not isinstance(raw, dict):
      raise TypeError("SymbolMetadata.from_dict expects a dict")
    raw = dict(raw)
    for key in ("coordinates", "decl_coordinates"):
      value = raw.get(key)
      if isinstance(value, dict):
        raw[key] = SourceCoordinate.from_dict(value)
    spec = raw.get("install_spec")
    if isinstance(spec, dict):
      raw["install_spec"] = InstallSpec.from_dict(spec)
    return cls(**raw)


CallEdgeBase = namedtuple(
    "CallEdgeBase",
    [
        "receiver",
        "callee_name",
        "call_kind",
        "resolved_target",
        "declared_path",
        "declared_file",
    ],
)
CallEdgeBase.__new__.__defaults__ = ("", None, None, None)


class CallEdge(CallEdgeBase):
  """One syntactic call site discovered in a symbol body.

  This is *evidence*, not a graph edge: `resolved_target` is only set when
  the callee was statically resolved to a symbol in the same package at
  extraction time. Unresolved edges are deliberately kept (with
  ``resolved_target=None``) so the Phase 3 import-resolution gate can see
  the intent; the dependency graph must never turn them into edges, since
  false edges would poison ``dependency_tree_hash``.

  ``declared_path``/``declared_file`` carry libclang *declaration* evidence
  (C++ tier 1): the callee's declared qualified path (`Eigen::Matrix`) and
  the realpath'd, package-root-relative file declaring it. Structural
  (tree-sitter) edges leave both None — spelling evidence only. The
  declaration home is authoritative over the call's spelling: attribution
  happens where the callee is declared, not how the call is spelled.

  Attributes:
    receiver: Source text of the receiver expression ("" for a bare call).
    callee_name: Unqualified callee identifier, e.g. ``helper`` in
      ``mod.helper()``; for ``Class::method`` in C++ it is ``method``.
    call_kind: One of ``plain`` (bare name), ``self``, ``class``,
      ``attribute`` (``obj.method()``), ``namespace`` (``ns::f()``).
    resolved_target: ``symbol_id`` of the resolved symbol, or None.
    declared_path: Declared qualified path of the callee (libclang C++
      evidence), e.g. ``Eigen::Matrix``; None for spelling-only edges.
    declared_file: Realpath'd, package-root-relative file that declares
      the callee (sibling evidence to ``declared_path``); None when the
      declaration is unknown (dependent templates).
  """

  CALL_KINDS = (
      "plain",
      "self",
      "class",
      "attribute",
      "namespace",
  )

  def __new__(cls,
              callee_name,
              call_kind,
              receiver="",
              resolved_target=None,
              declared_path=None,
              declared_file=None):
    if call_kind not in cls.CALL_KINDS:
      raise ValueError(f"CallEdge.call_kind must be one of {cls.CALL_KINDS!r}")
    _require_type("callee_name", callee_name, str)
    _require_type("receiver", receiver, str, allow_none=True)
    _require_type("declared_path", declared_path, str, allow_none=True)
    _require_type("declared_file", declared_file, str, allow_none=True)
    return super().__new__(
        cls,
        receiver=receiver,
        callee_name=callee_name,
        call_kind=call_kind,
        resolved_target=resolved_target,
        declared_path=declared_path,
        declared_file=declared_file,
    )

  def __getnewargs__(self):
    # Pickle reconstructs tuple subclasses positionally through
    # __getnewargs__ (field order) into __new__ (whose parameter order
    # here predates the field order). Emitting values in __new__'s own
    # parameter order keeps round-trips faithful; without this, a
    # CallEdge unpickles as (receiver, callee_name, ...) mis-routed
    # into (callee_name, call_kind, ...) and dodges validation.
    return (self.callee_name, self.call_kind, self.receiver, self.resolved_target,
            self.declared_path, self.declared_file)

  def to_dict(self):
    return dict(self._asdict())

  @classmethod
  def from_dict(cls, raw):
    if not isinstance(raw, dict):
      raise TypeError("CallEdge.from_dict expects a dict")
    return cls(**raw)


DynamicCallBase = namedtuple(
    "DynamicCallBase",
    [
        "receiver_expr",
        "method_name",
        "candidate_symbol_ids",
    ],
)
DynamicCallBase.__new__.__defaults__ = ((),)


class DynamicCall(DynamicCallBase):
  """A dynamic dispatch site with no statically resolvable target.

  Typical shape: ``self._strategy.run()`` where ``_strategy`` is set from
  several possible types. These records never become graph edges; they are
  stored so the summarization prompt can mention plausible candidates
  (``candidate_symbol_ids``), resolved later from intra-package symbols.

  Attributes:
    receiver_expr: Full receiver source text (e.g. ``self._strategy``).
    method_name: Method invoked on the receiver.
    candidate_symbol_ids: Symbol ids plausible as dispatch targets, or () if
      the extractor could not bound the set.
  """

  def __new__(cls, receiver_expr, method_name, candidate_symbol_ids=()):
    _require_type("receiver_expr", receiver_expr, str)
    _require_type("method_name", method_name, str)
    ids = _validate_string_list("candidate_symbol_ids", list(candidate_symbol_ids))
    return super().__new__(
        cls,
        receiver_expr=receiver_expr,
        method_name=method_name,
        candidate_symbol_ids=tuple(sorted(ids)),
    )

  def to_dict(self):
    raw = dict(self._asdict())
    raw["candidate_symbol_ids"] = list(raw["candidate_symbol_ids"])
    return raw

  @classmethod
  def from_dict(cls, raw):
    if not isinstance(raw, dict):
      raise TypeError("DynamicCall.from_dict expects a dict")
    return cls(**raw)


ModuleImportsBase = namedtuple(
    "ModuleImportsBase",
    [
        "imports",
        "bindings",
    ],
)
ModuleImportsBase.__new__.__defaults__ = ((), ())


class ModuleImports(ModuleImportsBase):
  """All imports/includes of exactly one source file.

  Import data is file-level, not symbol-level: a C++ header/impl merge
  produces one symbol from two files.
  ``imports`` is language-shaped: keys are the emitting adapter's
  declared import groups (Python emits ``python``, C++ emits
  ``cpp_system``/``cpp_local`` — see the adapters' ``IMPORT_GROUPS``
  declaration), values are the verbatim written-form strings of that
  group. Downstream stages (the import gate, the websearch lane)
  never hard-code this shape: they iterate the adapter's declared
  groups, so adding a language does not touch this record.
  ``bindings`` is deliberately language-neutral: the alias map a call
  site references (``pd.read_csv``) mapped to the module it was
  imported from (``pd=pandas``). Deliberately redundant with the
  module-carrying import group (the same dotted root appears in
  both): the Python adapter emits aliases *and* roots, and the
  usage-surface aggregator joins ``CallEdge.receiver`` against this
  map.
  """

  def __new__(cls, imports=None, bindings=()):
    return super().__new__(
        cls,
        imports={
            group: tuple(_validate_string_list(group, list(strings)))
            for group, strings in dict(imports or {}).items()
        },
        bindings=tuple(_validate_string_list("bindings", list(bindings))),
    )

  @classmethod
  def build(cls, imports=None, bindings=()):
    """Deduplicate and sort; call this instead of the raw constructor.

    Args:
      imports: Mapping of declared import-group name -> verbatim
        written-form strings (``{"python": [...], "bindings": []}`` /
        ``{"cpp_system": [...], "cpp_local": [...]}``). Order is
        normalized: groups sort by name, strings dedupe and sort
        within a group, so identical import sets hash identically.
      bindings: ``name=dotted.path`` alias strings.
    """
    return cls(
        imports={
            group: sorted(set(strings))
            for group, strings in sorted((imports or {}).items())
        },
        bindings=sorted(set(bindings)),
    )

  def to_dict(self):
    return {
        "imports": {
            group: list(strings) for group, strings in self.imports.items()
        },
        "bindings": list(self.bindings),
    }

  @classmethod
  def from_dict(cls, raw):
    if not isinstance(raw, dict):
      raise TypeError("ModuleImports.from_dict expects a dict")
    return cls(imports=raw.get("imports", {}), bindings=raw.get("bindings", ()))


ExtractedSymbolBase = namedtuple(
    "ExtractedSymbolBase",
    [
        "symbol_id",
        "kind",
        "qualified_name",
        "signature",
        "relative_path",
        "start_line",
        "end_line",
        "ast_hash",
        "docstring",
        "parent_symbol_id",
        "calls",
        "dynamic_calls",
        "keywords",
        "has_body",
        "decl_coordinates",
    ],
)
ExtractedSymbolBase.__new__.__defaults__ = (
    "",
    None,
    (),
    (),
    (),
    True,
    None,
)


class ExtractedSymbol(ExtractedSymbolBase):
  """A symbol discovered by a LanguageAdapter, pre-IndexStore.

  Kind "global" covers module-scope value bindings that are part of
  the searchable surface; parent_symbol_id is forbidden like class.

  This is the raw material for Phase 3: the indexer assigns summaries,
  installs specs, and builds the final `SymbolMetadata` records from it.
  Validation and serialization mirror the other data contracts so the same
  JSON pipeline applies. Sets are stored as sorted tuples to keep
  `to_dict()` -> `from_dict()` round-trips byte-stable.

  Attributes:
    symbol_id: Precomputed ``{package_id}::{qualified_name}``.
    kind: One of ``function``, ``method``, ``class``, ``struct``.
    qualified_name: Language-appropriate (``mod.fn``, ``Class.method``,
      ``ns::Class::method``).
    signature: One-line signature, no body.
    relative_path: Package-root-relative file of the *definition*.
    start_line, end_line: 1-based inclusive definition span.
    ast_hash: Normalized-AST hash of the definition subtree.
    docstring: Extracted doc comment ("" if none).
    parent_symbol_id: Enclosing class/struct symbol_id for methods.
    calls: Tuple of `CallEdge` call sites found in the body.
    dynamic_calls: Tuple of `DynamicCall` dispatch sites.
    keywords: Decorators / specifiers worth surfacing in summaries, sorted
      (e.g. ``("@staticmethod",)``, C++ ``("override", "constexpr")``).
    has_body: False only for C++ body-less declarations; the
      header/impl merge pairs these with their out-of-line definitions.
    decl_coordinates: ``(relative_path, start_line, end_line)`` of the
      *declaration* when the definition lives elsewhere, else
      None. Set by the C++ header/impl merge.
  """

  KINDS = ("function", "method", "class", "struct", "global")

  def __new__(
      cls,
      symbol_id,
      kind,
      qualified_name,
      signature,
      relative_path,
      start_line,
      end_line,
      ast_hash,
      docstring="",
      parent_symbol_id=None,
      calls=(),
      dynamic_calls=(),
      keywords=(),
      has_body=True,
      decl_coordinates=None,
  ):
    if kind not in cls.KINDS:
      raise ValueError(f"ExtractedSymbol.kind must be one of {cls.KINDS!r}")
    if kind == "method" and not parent_symbol_id:
      raise ValueError("Kind 'method' requires parent_symbol_id")
    if kind in ("class", "struct", "global") and parent_symbol_id:
      raise ValueError("Kind 'class', 'struct' or 'global' forbids parent_symbol_id")
    _require_type("symbol_id", symbol_id, str)
    _require_type("qualified_name", qualified_name, str)
    _require_type("signature", signature, str)
    _require_type("relative_path", relative_path, str)
    _require_type("ast_hash", ast_hash, str)
    _require_type("docstring", docstring, str)
    for name in ("start_line", "end_line"):
      _require_type(name, locals()[name], int)
    if start_line < 1 or end_line < start_line:
      raise ValueError(f"Invalid line range {start_line}..{end_line}")
    if relative_path.startswith("/") or ".." in relative_path.split("/"):
      raise ValueError("The relative_path must be package-root-relative")
    for edge in calls:
      _require_type("calls[*]", edge, CallEdge)
    for call in dynamic_calls:
      _require_type("dynamic_calls[*]", call, DynamicCall)
    # tuple() over the already-validated lists/tuples; item types were checked
    # individually above so the tuple copy cannot smuggle in a wrong type.
    if decl_coordinates is not None:
      _require_tuple_span("decl_coordinates", decl_coordinates)
    if not has_body and kind not in ("method", "function"):
      raise ValueError(
          "A has_body=False value is only meaningful for methods/functions")
    return super().__new__(
        cls,
        symbol_id=symbol_id,
        kind=kind,
        qualified_name=qualified_name,
        signature=signature,
        relative_path=relative_path,
        start_line=start_line,
        end_line=end_line,
        ast_hash=ast_hash,
        docstring=docstring,
        parent_symbol_id=parent_symbol_id,
        calls=tuple(calls),
        dynamic_calls=tuple(dynamic_calls),
        keywords=tuple(sorted(_validate_string_list("keywords", list(keywords)))),
        has_body=bool(has_body),
        decl_coordinates=decl_coordinates,
    )

  @staticmethod
  def make_symbol_id(package_id, qualified_name):
    """Same scheme as `SymbolMetadata.make_symbol_id`; adapters prefill it."""
    return f"{package_id}::{qualified_name}"

  def to_dict(self):
    raw = dict(self._asdict())
    raw["calls"] = [edge.to_dict() for edge in raw["calls"]]
    raw["dynamic_calls"] = [call.to_dict() for call in raw["dynamic_calls"]]
    raw["keywords"] = list(raw["keywords"])
    if raw["decl_coordinates"] is not None:
      raw["decl_coordinates"] = list(raw["decl_coordinates"])
    return raw

  @classmethod
  def from_dict(cls, raw):
    if not isinstance(raw, dict):
      raise TypeError("ExtractedSymbol.from_dict expects a dict")
    raw = dict(raw)
    raw["calls"] = [CallEdge.from_dict(edge) for edge in raw.get("calls", [])]
    raw["dynamic_calls"] = [
        DynamicCall.from_dict(call) for call in raw.get("dynamic_calls", [])
    ]
    if raw.get("decl_coordinates") is not None:
      raw["decl_coordinates"] = tuple(raw["decl_coordinates"])
    return cls(**raw)

  def _replace_cooked(self, **kwargs):
    """`_replace` re-runs the cooked `__new__`, preserving validation."""
    return type(self)(**{**self._asdict(), **kwargs})


def disambiguate_overloads(extracted_symbols):
  """Assign deterministic ids when several symbols share one name.

  Two C++ overloads of ``ns::func`` extract the same symbol_id (ids
  hash the qualified name only), and a duplicate id with different
  content is rejected downstream. Overloads are ordered by
  ``(relative_path, start_line, end_line)``; the first keeps the bare
  id and later ones gain a ``#2``, ``#3``, ... suffix. Symbols with
  unique names are returned unchanged. Statically resolved call edges
  are unaffected: edges were built against the bare id, which the
  primary overload retains, so bare-name calls land on the primary.

  Args:
    extracted_symbols: iterable of ExtractedSymbol.

  Returns:
    list of ExtractedSymbol, in input order.
  """
  grouped = {}
  for symbol in extracted_symbols:
    grouped.setdefault(symbol.qualified_name, []).append(symbol)
  suffixed = {}
  for group in grouped.values():
    if len(group) < 2:
      continue
    ranked = sorted(group, key=lambda s: (s.relative_path, s.start_line, s.end_line))
    for position, symbol in enumerate(ranked):
      if position:
        suffixed[id(symbol)] = f"{symbol.qualified_name}#{position + 1}"
  result = []
  for symbol in extracted_symbols:
    new_name = suffixed.get(id(symbol))
    if new_name is None:
      result.append(symbol)
      continue
    # Ids are `{package_id}::{qualified_name}` by construction; swap the
    # name in the tail instead of re-deriving the prefix (ExtractedSymbol
    # does not carry package_id as a field).
    tail_len = len(symbol.qualified_name)
    if symbol.symbol_id[-tail_len:] == symbol.qualified_name:
      prefix = symbol.symbol_id[:-tail_len]
    else:
      prefix = symbol.symbol_id + "::"
    result.append(
        symbol._replace_cooked(
            symbol_id=f"{prefix}{new_name}",
            qualified_name=new_name,
        ))
  return result


def content_digest(parts):
  """SHA-256 over a canonical serialization of the given parts.

  Used for SCC cluster hashes and summary-input fingerprints:
  the input order is caller-fixed; elements are hashed in the given
  order, dicts are sorted-key normalized.
  """
  hasher = hashlib.sha256()
  for part in parts:
    hasher.update(
        json.dumps(_freeze_jsonish(part), sort_keys=True, default=str).encode("utf-8"))
    hasher.update(b"\x1f")
  return hasher.hexdigest()
