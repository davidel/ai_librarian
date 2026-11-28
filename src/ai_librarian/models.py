"""Shared data contracts (plan §4).

Read-only record-like values are `collections.namedtuple` instances,
constructed with keyword arguments. Every contract exposes explicit
`to_dict()` / `from_dict()` serialization with strict runtime checks
where data crosses process or storage boundaries (plan §4).
"""

import hashlib
import json
from collections import namedtuple

__all__ = [
    "InstallSpec",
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


def _validate_string_list(name, value):
  if value is None:
    return []
  if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
    raise TypeError(f"{name} must be a list of str")
  return list(value)


def _require_type(name, value, expected, allow_none=False):
  if value is None and allow_none:
    return None
  if not isinstance(value, expected):
    raise TypeError(f"{name} must be {expected}, got {type(value)}")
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
  """How a coding agent installs and imports the owning library (§4.1)."""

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
    return dict(self._asdict())

  @classmethod
  def from_dict(cls, raw):
    if not isinstance(raw, dict):
      raise TypeError("InstallSpec.from_dict expects a dict")
    return cls(**raw)


class PackageRecord(PackageRecordBase):
  """Package identity, origin, and portable path anchors (§4.2)."""

  ORIGIN_TYPES = ("local", "github", "git_url")
  LANGUAGES = ("python", "cpp")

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
    if origin_type not in cls.ORIGIN_TYPES:
      raise ValueError(f"PackageRecord.origin_type must be one of {cls.ORIGIN_TYPES!r}")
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
    raw = dict(self._asdict())
    if raw["install_spec"] is not None:
      raw["install_spec"] = raw["install_spec"].to_dict()
    return raw

  @classmethod
  def from_dict(cls, raw):
    if not isinstance(raw, dict):
      raise TypeError("PackageRecord.from_dict expects a dict")
    raw = dict(raw)
    spec = raw.get("install_spec")
    if isinstance(spec, dict):
      raw["install_spec"] = InstallSpec.from_dict(spec)
    return cls(**raw)


class SourceCoordinate(SourceCoordinateBase):
  """Portable file+line location of a symbol definition (§4.3)."""

  def __new__(cls, package_id, version, relative_path, start_line, end_line, ast_hash):
    for name in ("package_id", "version", "relative_path", "ast_hash"):
      _require_type(name, locals()[name], str)
    for name in ("start_line", "end_line"):
      _require_type(name, locals()[name], int)
    if start_line < 1 or end_line < start_line:
      raise ValueError(f"invalid line range {start_line}..{end_line}")
    if relative_path.startswith("/") or ".." in relative_path.split("/"):
      raise ValueError("relative_path must be package-root-relative")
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
  """The core searchable unit stored in the index (§4.4)."""

  KINDS = ("function", "method", "class")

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
  ):
    if kind not in cls.KINDS:
      raise ValueError(f"SymbolMetadata.kind must be one of {cls.KINDS!r}")
    if kind == "method" and not parent_symbol_id:
      raise ValueError('kind == "method" requires parent_symbol_id')
    if len(summary) > 300:
      raise ValueError("summary must be <= 300 characters (plan §4.4)")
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


def content_digest(parts):
  """SHA-256 over a canonical serialization of the given parts.

  Used for SCC cluster hashes and summary-input fingerprints (§5.4):
  the input order is caller-fixed; elements are hashed in the given
  order, dicts are sorted-key normalized.
  """
  hasher = hashlib.sha256()
  for part in parts:
    hasher.update(
        json.dumps(_freeze_jsonish(part), sort_keys=True, default=str).encode("utf-8"))
    hasher.update(b"\x1f")
  return hasher.hexdigest()
