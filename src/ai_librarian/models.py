"""Shared data contracts.

Record-like values are plain read-only classes (no public mutation,
construction-time validation), sharing a small `_Record` base for
field-wise equality, dict serialization, and validated copy.
Every contract exposes explicit `to_dict()` / `from_dict()`
serialization with strict runtime checks where data crosses process
or storage boundaries.

These contracts are the *schema* of ai_librarian's data flow. Every
stage produces/consumes them:

  InstallSpec            -> LLM-generated install instructions
                              (source_loader -> pipeline -> store)
  PackageRecord          -> the identity of an indexed package
  SourceCoordinate       -> file+line anchor of a symbol definition
  SymbolMetadata         -> searchable record backing the index
  ExtractedSymbol        -> adapter-side pre-index symbol + call graph
  ModuleImports          -> file-level imports/includes per source file

Fields are plain attributes; construction validates and normalizes
their values. `to_dict()`/`from_dict()` cross the JSON boundary
when writing to / reading from the SQLite store, so the on-disk format
is self-describing and versionable.
"""

import hashlib
import json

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


def _validate_string_tuple(name, value):
  """Validate `value` as a sequence of str, normalizing to a tuple.

  Args:
    name: field name used in error messages.
    value: the value to validate (list or tuple of str).

  Returns:
    A tuple of str (copy of the input).
  """
  if (not isinstance(value, (list, tuple)) or
      not all(isinstance(item, str) for item in value)):
    raise TypeError(f"Field {name} must be a tuple of str")
  return tuple(value)


def _validate_string_map(name, value):
  """Validate `value` as a dict of str to str, normalizing None to {}.

  Args:
    name: field name used in error messages.
    value: the value to validate, or None to return {}.

  Returns:
    A dict of str to str (copy of the input).
  """
  if value is None:
    return {}
  if (not isinstance(value, dict) or not all(
      isinstance(key, str) and isinstance(item, str) for key, item in value.items())):
    raise TypeError(f"Field {name} must be a dict of str to str")
  return dict(value)


def _validate_fact_origin(name, value):
  """Validate a fact-provenance value against the shared vocabulary."""
  if value not in PackageRecord.FACT_ORIGINS:
    raise ValueError(f"PackageRecord.{name} must be one of "
                     f"{PackageRecord.FACT_ORIGINS!r}")
  return value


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


class _Record:
  """Shared record behavior: equality, dict codec, validated copy.

  Plain classes, not namedtuples: every consumer reads records by
  attribute and nothing relies on tuple indexing, so the namedtuple
  machinery (base-class/field-order echo, `__getnewargs__` pickle
  re-marshalling) carried cost without use. Only field-wise equality
  is inherited behavior worth keeping — records compare equal when
  every field does. Records stay unhashable by design; nothing puts
  one in a set or dict key (ids and paths serve that role).

  Serialization is declared per subclass:
    _TUPLE_LISTS     tuple-valued fields <-> JSON lists (e.g. keywords)
    _NESTED_RECORDS  (field, record type) pairs <-> nested dicts
    _RECORD_LISTS    (field, record type) pairs <-> lists of dicts
  """

  _TUPLE_LISTS = ()
  _NESTED_RECORDS = ()
  _RECORD_LISTS = ()

  def __eq__(self, other):
    if self.__class__ is not other.__class__:
      return NotImplemented
    return vars(self) == vars(other)

  def to_dict(self):
    """Serialize to a plain dict per the declared codec."""
    raw = {}
    for name, value in vars(self).items():
      raw[name] = list(value) if isinstance(value, tuple) else value
    for name, _record_type in self._NESTED_RECORDS:
      if raw[name] is not None:
        raw[name] = raw[name].to_dict()
    for name, _record_type in self._RECORD_LISTS:
      raw[name] = [item.to_dict() for item in raw[name]]
    return raw

  @classmethod
  def from_dict(cls, raw):
    """Deserialize from a plain dict per the declared codec."""
    if not isinstance(raw, dict):
      raise TypeError(f"{cls.__name__}.from_dict expects a dict")
    kwargs = dict(raw)
    for name, record_type in cls._NESTED_RECORDS:
      value = kwargs.get(name)
      if isinstance(value, dict):
        kwargs[name] = record_type.from_dict(value)
    for name, record_type in cls._RECORD_LISTS:
      kwargs[name] = [record_type.from_dict(item) for item in kwargs.get(name, [])]
    for name in cls._TUPLE_LISTS:
      if isinstance(kwargs.get(name), list):
        kwargs[name] = tuple(kwargs[name])
    return cls(**kwargs)

  def replace(self, **kwargs):
    """Return a copy with fields replaced; re-runs __init__ validation."""
    return type(self)(**{**vars(self), **kwargs})

  def _replace_cooked(self, **kwargs):
    return self.replace(**kwargs)


class InstallSpec(_Record):
  """How a coding agent installs and imports the owning library."""

  METHODS = (
      "pip",
      "cmake_fetchcontent",
      "apt",
      "conan",
      "vcpkg",
      "custom",
  )

  def __init__(
      self,
      method,
      commands,
      import_snippet,
      prerequisites=None,
      verification="unverified",
      derived_from=None,
  ):
    if method not in self.METHODS:
      raise ValueError(f"InstallSpec.method must be one of {self.METHODS!r}")
    self.method = method
    self.commands = _validate_string_list("commands", commands)
    self.import_snippet = import_snippet
    self.prerequisites = _validate_string_list("prerequisites", prerequisites)
    self.verification = verification
    self.derived_from = derived_from


#: Canonical language keys of the multi-language index, alphabetical.
#: Every package and symbol carries exactly one of these standard names;
#: adapters register under one of them, and every search must specify one.
#: A new language's standard name is added here in the same change that
#: ships its adapter.
LANGUAGE_TAGS = ("cpp", "go", "java", "js", "python", "rust", "sv", "ts")


def validate_language(language, owner="language"):
  """Return `language` if it is a canonical tag, else raise ValueError."""
  if language not in LANGUAGE_TAGS:
    raise ValueError(f"{owner} must be one of {LANGUAGE_TAGS!r}; "
                     f"got {language!r}")
  return language


class PackageRecord(_Record):
  """Package identity, origin, and portable path anchors."""

  ORIGIN_TYPES = ("local", "github", "git_url")
  LANGUAGES = LANGUAGE_TAGS
  FACT_ORIGINS = ("derived", "manifest", "observed", "unverified", "unknown")

  _NESTED_RECORDS = (("install_spec", InstallSpec),)
  _TUPLE_LISTS = ("import_roots", "cmake_targets", "languages")

  def __init__(
      self,
      package_id,
      name,
      version,
      language,
      origin_type,
      root_folder_name,
      repo_url=None,
      repo_subpath="",
      install_spec=None,
      languages=None,
      import_roots=(),
      import_origin="unknown",
      cmake_targets=(),
      cmake_origin="unknown",
      script_names=None,
  ):
    """Create a portable package identity record.

    Args:
      package_id: Stable ``{protocol}:{relative_path}`` id.
      name: Human-readable package name.
      version: Resolved version string.
      language: Primary language, one of LANGUAGE_TAGS (a canonical
        language key); must equal ``languages[0]`` when given.
      languages: All participating languages as a tuple of canonical
        tags, primary first; None derives ``(language,)``.
      origin_type: One of ORIGIN_TYPES.
      root_folder_name: Directory name at the package root.
      repo_url: Normalized remote URL (None for local packages).
      repo_subpath: Subpath within the repo (default "").
      install_spec: Resolved InstallSpec or None.
      import_roots: Top-level importable names derived from the tree
        or declared by a manifest (Python packages).
      import_origin: Provenance of `import_roots`.
      cmake_targets: Linkable CMake target names declared by the
        package's CMake manifests.
      cmake_origin: Provenance of `cmake_targets`.
      script_names: Console entry-point names mapped to their
        ``module:func`` targets.
    """
    if origin_type not in self.ORIGIN_TYPES:
      raise ValueError(
          f"PackageRecord.origin_type must be one of {self.ORIGIN_TYPES!r}")
    self._check_language(language)
    if languages is None:
      languages = (language,)
    languages = _validate_string_tuple("languages", languages)
    if not languages:
      raise ValueError("PackageRecord.languages must be non-empty")
    if len(set(languages)) != len(languages):
      raise ValueError("PackageRecord.languages must not contain duplicates")
    for tag in languages:
      self._check_language(tag)
    if languages[0] != language:
      raise ValueError(f"PackageRecord.language must be languages[0]; got {language!r} "
                       f"for languages {languages!r}")
    self.package_id = package_id
    self.name = name
    self.version = version
    self.language = language
    self.languages = languages
    self.origin_type = origin_type
    self.repo_url = repo_url
    self.root_folder_name = root_folder_name
    self.repo_subpath = repo_subpath
    self.install_spec = install_spec
    self.import_roots = _validate_string_tuple("import_roots", import_roots)
    self.import_origin = _validate_fact_origin("import_origin", import_origin)
    self.cmake_targets = _validate_string_tuple("cmake_targets", cmake_targets)
    self.cmake_origin = _validate_fact_origin("cmake_origin", cmake_origin)
    self.script_names = _validate_string_map("script_names", script_names)

  @staticmethod
  def _check_language(language):
    """Validate `language` against the canonical language keys."""
    validate_language(language, owner="PackageRecord.language")


class SourceCoordinate(_Record):
  """Portable file+line location of a symbol definition."""

  def __init__(self, package_id, version, relative_path, start_line, end_line,
               ast_hash):
    for name in ("package_id", "version", "relative_path", "ast_hash"):
      _require_type(name, locals()[name], str)
    for name in ("start_line", "end_line"):
      _require_type(name, locals()[name], int)
    if start_line < 1 or end_line < start_line:
      raise ValueError(f"Invalid line range {start_line}..{end_line}")
    if relative_path.startswith("/") or ".." in relative_path.split("/"):
      raise ValueError("The relative_path must be package-root-relative")
    self.package_id = package_id
    self.version = version
    self.relative_path = relative_path
    self.start_line = start_line
    self.end_line = end_line
    self.ast_hash = ast_hash


class SymbolMetadata(_Record):
  """The core searchable unit stored in the index."""

  KINDS = ("function", "method", "class", "struct", "global", "module", "interface",
           "package")

  _NESTED_RECORDS = (
      ("coordinates", SourceCoordinate),
      ("decl_coordinates", SourceCoordinate),
      ("install_spec", InstallSpec),
  )

  def __init__(
      self,
      symbol_id,
      package_id,
      language,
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
    validate_language(language, owner="SymbolMetadata.language")
    if kind not in self.KINDS:
      raise ValueError(f"SymbolMetadata.kind must be one of {self.KINDS!r}")
    if kind == "method" and not parent_symbol_id:
      raise ValueError("Kind 'method' requires parent_symbol_id")
    if len(summary) > max_summary_chars:
      raise ValueError(f"The summary must be <= {max_summary_chars} characters")
    self.symbol_id = symbol_id
    self.package_id = package_id
    self.language = language
    self.parent_symbol_id = parent_symbol_id
    self.kind = kind
    self.qualified_name = qualified_name
    self.signature = signature
    self.summary = summary
    self.parameters_desc = dict(parameters_desc or {})
    self.install_spec = install_spec
    self.coordinates = coordinates
    self.decl_coordinates = decl_coordinates
    self.source_snapshot = source_snapshot

  @staticmethod
  def make_symbol_id(package_id, qualified_name):
    # "|" separates the package prefix from the qualified name. It is
    # unambiguous for every language: package ids never contain it
    # (they use ":" and "/"), Python names use ".", and C++ names use
    # "::" and "." -- so the first "|" always marks the boundary.
    return f"{package_id}|{qualified_name}"


class CallEdge(_Record):
  """A statically resolvable call edge produced by a LanguageAdapter.

  Attributes:
    receiver: Source text of the receiver expression ("" when none).
    callee_name: Final callee segment as written (``read_csv``).
    call_kind: One of CALL_KINDS.
    resolved_target: Dotted path of the resolved callee (``pandas.read_csv``),
      None for spelling-only edges.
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

  def __init__(self,
               callee_name,
               call_kind,
               receiver="",
               resolved_target=None,
               declared_path=None,
               declared_file=None):
    if call_kind not in self.CALL_KINDS:
      raise ValueError(f"CallEdge.call_kind must be one of {self.CALL_KINDS!r}")
    _require_type("callee_name", callee_name, str)
    _require_type("receiver", receiver, str, allow_none=True)
    _require_type("declared_path", declared_path, str, allow_none=True)
    _require_type("declared_file", declared_file, str, allow_none=True)
    self.receiver = receiver
    self.callee_name = callee_name
    self.call_kind = call_kind
    self.resolved_target = resolved_target
    self.declared_path = declared_path
    self.declared_file = declared_file


class DynamicCall(_Record):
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

  _TUPLE_LISTS = ("candidate_symbol_ids",)

  def __init__(self, receiver_expr, method_name, candidate_symbol_ids=()):
    _require_type("receiver_expr", receiver_expr, str)
    _require_type("method_name", method_name, str)
    ids = _validate_string_list("candidate_symbol_ids", list(candidate_symbol_ids))
    self.receiver_expr = receiver_expr
    self.method_name = method_name
    self.candidate_symbol_ids = tuple(sorted(ids))


class ModuleImports(_Record):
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
  ``guarded`` is an optional annotation: spellings recorded inside a
  preprocessor guard (`` `ifndef SYNT `` / ``#ifdef`` …). It is
  carried for provenance only — no stage changes verdicts because of
  it.
  """

  def __init__(self, imports=None, bindings=(), guarded=()):
    self.imports = {
        group: tuple(_validate_string_list(group, list(strings)))
        for group, strings in dict(imports or {}).items()
    }
    self.bindings = tuple(_validate_string_list("bindings", list(bindings)))
    self.guarded = frozenset(_validate_string_list("guarded", list(guarded)))

  @classmethod
  def build(cls, imports=None, bindings=(), guarded=()):
    """Deduplicate and sort; call this instead of the raw constructor.

    Args:
      imports: Mapping of declared import-group name -> verbatim
        written-form strings (``{"python": [...], "bindings": []}`` /
        ``{"cpp_system": [...], "cpp_local": [...]}``). Order is
        normalized: groups sort by name, strings dedupe and sort
        within a group, so identical import sets hash identically.
      bindings: ``name=dotted.path`` alias strings.
      guarded: Spellings recorded under a preprocessor guard.
    """
    return cls(
        imports={
            group: sorted(set(strings))
            for group, strings in sorted((imports or {}).items())
        },
        bindings=sorted(set(bindings)),
        guarded=sorted(set(guarded)),
    )

  def to_dict(self):
    """Serialize ModuleImports to plain lists (groups keep their shape)."""
    return {
        "imports": {
            group: list(strings) for group, strings in self.imports.items()
        },
        "bindings": list(self.bindings),
        "guarded": sorted(self.guarded),
    }

  @classmethod
  def from_dict(cls, raw):
    if not isinstance(raw, dict):
      raise TypeError("ModuleImports.from_dict expects a dict")
    return cls(imports=raw.get("imports", {}),
               bindings=raw.get("bindings", ()),
               guarded=raw.get("guarded", ()))


class ExtractedSymbol(_Record):
  """A symbol discovered by a LanguageAdapter, pre-IndexStore.

  Kind "global" covers module-scope value bindings that are part of
  the searchable surface; parent_symbol_id is forbidden like class.

  This is the raw material of the index: the pipeline validates,
  summarizes, and converts these into SymbolMetadata rows.

  Attributes:
    symbol_id: `{package_id}|{qualified_name}` (adapters prefill with
      `make_symbol_id` and an empty package id; the graph stage
      rebinds it with the real package id -- see
      :meth:`with_package_id`).
    kind: One of KINDS.
    qualified_name: Dotted symbol name (module-qualified).
    signature: Verbatim source text of the def/decl signature.
    relative_path: Package-root-relative file (never absolute).
    start_line/end_line: 1-based span of the definition.
    ast_hash: Content hash of the definition body (staleness checks).
    docstring: Raw docstring/comment text or "".
    leading_comments: Normalized text of the comment block immediately
      preceding the definition (comment markers stripped), or "" when
      none. Fed to the summarizing LLM as author documentation; part
      of the summary freshness inputs (both the normalized-AST hash
      and the C++ USR hash ignore comments).
    parent_symbol_id: Containing symbol (class) for nested defs; None
      for module-level symbols.
    calls: tuple of CallEdge.
    dynamic_calls: tuple of DynamicCall.
    keywords: deduplicated lowercase keywords for lexical recall.
    has_body: False for declarations without a body (C++ headers).
    decl_coordinates: Optional ``(relative_path, start, end)`` of the
      declaration site when the definition lives elsewhere.
  """

  KINDS = ("function", "method", "class", "struct", "global", "module", "interface",
           "package")

  _TUPLE_LISTS = ("keywords", "decl_coordinates")
  _RECORD_LISTS = (
      ("calls", CallEdge),
      ("dynamic_calls", DynamicCall),
  )

  def __init__(
      self,
      symbol_id,
      kind,
      qualified_name,
      signature,
      relative_path,
      start_line,
      end_line,
      ast_hash,
      docstring="",
      leading_comments="",
      parent_symbol_id=None,
      calls=(),
      dynamic_calls=(),
      keywords=(),
      has_body=True,
      decl_coordinates=None,
  ):
    if kind not in self.KINDS:
      raise ValueError(f"ExtractedSymbol.kind must be one of {self.KINDS!r}")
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
    _require_type("leading_comments", leading_comments, str)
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
    if decl_coordinates is not None:
      _require_tuple_span("decl_coordinates", decl_coordinates)
    if not has_body and kind not in ("method", "function"):
      raise ValueError(
          "A has_body=False value is only meaningful for methods/functions")
    self.symbol_id = symbol_id
    self.kind = kind
    self.qualified_name = qualified_name
    self.signature = signature
    self.relative_path = relative_path
    self.start_line = start_line
    self.end_line = end_line
    self.ast_hash = ast_hash
    self.docstring = docstring
    self.leading_comments = leading_comments
    self.parent_symbol_id = parent_symbol_id
    self.calls = tuple(calls)
    self.dynamic_calls = tuple(dynamic_calls)
    self.keywords = tuple(sorted(_validate_string_list("keywords", list(keywords))))
    self.has_body = bool(has_body)
    self.decl_coordinates = decl_coordinates

  @staticmethod
  def make_symbol_id(package_id, qualified_name):
    """Same scheme as `SymbolMetadata.make_symbol_id`; adapters prefill it."""
    return SymbolMetadata.make_symbol_id(package_id, qualified_name)

  def with_package_id(self, package_id):
    """Copy with the real package prefix filled into symbol_id.

    Adapters extract in a package-agnostic context, so they prefill
    `symbol_id` with an empty package id (`|qualified.name`). The
    graph stage rebinds every extracted symbol once the owning
    package is known; `parent_symbol_id` is remapped through the
    same scheme so class->method links keep resolving.
    """
    new_id = SymbolMetadata.make_symbol_id(package_id, self.qualified_name)
    new_parent = None
    if self.parent_symbol_id is not None:
      # The parent's qualified name is this id's tail after the
      # adapter's empty prefix; recover it and rebind identically.
      # `str.partition` splits on the first "|", which the adapter
      # prefill guarantees is the package boundary.
      _, _, parent_name = self.parent_symbol_id.partition("|")
      new_parent = SymbolMetadata.make_symbol_id(package_id, parent_name)
    return self._replace_cooked(symbol_id=new_id, parent_symbol_id=new_parent)


def disambiguate_overloads(extracted_symbols):
  """Assign deterministic ids when several symbols share one name.

  Two C++ overloads of ``ns::func`` extract the same symbol_id (ids
  hash the qualified name only), and a duplicate id with different
  content is rejected downstream. Overloads are ordered by
  ``(relative_path, start_line, end_line)``; the second and later get
  ``#2``, ``#3``, ... suffixes appended to qualified_name (and thus to
  symbol_id).

  Args:
    extracted_symbols: list of ExtractedSymbol.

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
    # Ids are `{package_id}|{qualified_name}` by construction; swap the
    # name in the tail instead of re-deriving the prefix (ExtractedSymbol
    # does not carry package_id as a field).
    tail_len = len(symbol.qualified_name)
    if symbol.symbol_id[-tail_len:] == symbol.qualified_name:
      new_id = symbol.symbol_id[:-tail_len] + new_name
    else:
      raise ValueError(f"The symbol_id {symbol.symbol_id!r} does not end with "
                       f"the qualified name {symbol.qualified_name!r}")
    result.append(symbol._replace_cooked(qualified_name=new_name, symbol_id=new_id))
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
