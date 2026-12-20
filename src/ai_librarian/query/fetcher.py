"""`fetch_symbol_source`: resolve a symbol's source for agents.

Second half of the two-phase discovery protocol: after
`search_library` ranks candidates, this resolves the chosen symbol to
actual source stored in the index at index time. The definition span
is sliced from those exact bytes, so the index resolves even after
the original tree is moved or deleted. When no stored text covers
the symbol's span, the result honestly reports ``unavailable``.

Data flow:

  store.get("symbol", symbol_id) -> record {package_id, qualified_name,
    signature, summary, relative_path, start_line, end_line, ast_hash}
  store.get("package", package_id) -> record {name, origin_type,
    repo_url, repo_subpath, root_folder_name}
  SourceCoordinate{package_id, version, relative_path, start_line,
    end_line, ast_hash} + store.get_file(package_id, relative_path)
    -> span text or unavailable

Why `SourceCoordinate`: it bundles everything needed to locate a
definition — package identity, file path, line span, and an AST hash
for change detection. The fetcher never guesses; every field comes
from what was persisted at index time.

`include_internal_deps` attaches depth-1 callees that live in *other*
indexed packages (the graph edges the indexer persisted), each resolved
with the same stored-text logic, so one call exposes the internal
dependency closure.
"""

import logging

from ai_librarian.parsing.language_registry import adapter_for_language

__all__ = ["SourceFetcher"]

_LOG = logging.getLogger(__name__)


def _package_block(pkg):
  """Whitelist `package` block for fetch payloads, or None when absent.

  Exposes only how the library is meant to be present: identity fields
  plus the install spec's provisioning hint. The spec's `commands` and
  `import_snippet` never leave the index — `provisioning` is a
  precondition to check, not a command to run.
  """
  if not pkg:
    return None
  spec = pkg.get("install_spec")
  provisioning = None
  if spec:
    provisioning = {
        "method": spec.get("method"),
        "verification": spec.get("verification"),
        "derived_from": spec.get("derived_from"),
        "prerequisites": list(spec.get("prerequisites") or []),
    }
  return {
      "package_id": pkg.get("package_id"),
      "name": pkg.get("name"),
      "version": pkg.get("version"),
      "language": pkg.get("language"),
      "origin_type": pkg.get("origin_type"),
      "repo_url": pkg.get("repo_url"),
      "repo_subpath": pkg.get("repo_subpath", ""),
      "import_roots": list(pkg.get("import_roots") or []),
      "provisioning": provisioning,
      "link": _link_block(pkg),
      "invocation": _invocation_block(pkg),
  }


def _link_block(pkg):
  """Wire `link` block from the package's CMake facts, or None."""
  targets = list(pkg.get("cmake_targets") or [])
  if not targets:
    return None
  return {
      "cmake": targets,
      "origin": pkg.get("cmake_origin") or "unknown",
      "derived_from": "CMakeLists.txt",
  }


def _invocation_block(pkg):
  """Wire `invocation` block from the package's console scripts, or None."""
  scripts = pkg.get("script_names") or {}
  if not scripts:
    return None
  return {
      "scripts": dict(scripts),
      "origin": "manifest",
      "derived_from": _scripts_source(pkg),
  }


def _scripts_source(pkg):
  """Manifest fragment that declared the package's console scripts."""
  spec = pkg.get("install_spec") or {}
  derived = spec.get("derived_from")
  if derived:
    return f"{derived}#[project.scripts]"
  return "pyproject.toml#[project.scripts]"


def _interpretation(record, package):
  """How an agent should import/include this symbol, honestly derived.

  The owning adapter derives the form from the symbol's own language
  tag (stamped at index time), falling back to the package primary
  for pre-multi-language records. When nothing honest can be said the
  unknown form is emitted — present-but-null, never fabricated.
  """
  unknown = {
      "kind": "unknown",
      "snippet": None,
      "symbol_ref": None,
      "origin": "unknown"
  }
  if not package:
    return unknown
  # The symbol's own language tag wins: in a mixed package the
  # primary language would misdescribe every other lane's symbols.
  # Pre-multi-language records have no tag and fall back as before.
  language = record.get("language") or package.get("language")
  adapter_cls = adapter_for_language(language) if language else None
  if adapter_cls is None:
    return unknown
  derived = adapter_cls.interpretation(record, package)
  return derived if derived is not None else unknown


def _slice_span(text, start_line, end_line):
  """Slice a 1-based inclusive line span from stored text."""
  lines = text.splitlines(keepends=True)
  if not lines or start_line > len(lines):
    return None
  return "".join(lines[start_line - 1:end_line])


class SourceFetcher:
  """Serving-side `fetch_symbol_source` over an IndexStore.

  Args:
    store: the shared IndexStore. Source text is read from files the
      store keeps alongside the package records.
  """

  def __init__(self, store):
    self._store = store

  def fetch(self, symbol_id, include_internal_deps=False):
    """Resolve one symbol to stored text (+ optional internal deps)."""
    record = self._store.get("symbol", symbol_id)
    if record is None or not record.get("coordinates"):
      raise LookupError(f"Unknown symbol_id {symbol_id!r}")
    coordinates = record["coordinates"]
    package = self._store.get("package", record.get("package_id")) or {}
    resolved = self._resolve_source(record.get("package_id"), coordinates)
    result = {
        "symbol_id": symbol_id,
        "qualified_name": record.get("qualified_name"),
        "kind": record.get("kind"),
        "signature": record.get("signature"),
        "summary": record.get("summary"),
        "package_id": record.get("package_id"),
        "package_name": package.get("name"),
        "coordinates": {
            "relative_path": coordinates["relative_path"],
            "start_line": coordinates["start_line"],
            "end_line": coordinates["end_line"],
        },
        "decl_coordinates": record.get("decl_coordinates"),
        "source_text": resolved["text"],
        "source_location": resolved["location"],
        "interpretation": _interpretation(record, package),
        "package": _package_block(package),
    }
    if include_internal_deps:
      result["internal_deps"] = self._internal_deps(symbol_id, record.get("package_id"))
    return result

  def _resolve_source(self, package_id, coordinates):
    """Slice the symbol span from stored text, or report unavailable."""
    stored = self._store.get_file(package_id, coordinates["relative_path"])
    if stored is not None:
      text = _slice_span(stored, coordinates["start_line"], coordinates["end_line"])
      if text is not None:
        return {"text": text, "location": "index"}
    return {"text": None, "location": "unavailable"}

  def _internal_deps(self, symbol_id, owner_package_id):
    """Depth-1 callees living in other indexed packages.

    Edges are the indexer's persisted resolution of the import gate,
    so "different package_id" is exactly the INTERNAL cross-package
    verdict materialized into the graph. Intra-package callees are
    excluded: the agent reaches them with a plain fetch call.
    """
    attached = []
    for dep_id in self._store.dependencies(symbol_id):
      record = self._store.get("symbol", dep_id)
      if record is None:
        _LOG.warning("Dependency %r of %r has no record; skipped", dep_id, symbol_id)
        continue
      package_id = record.get("package_id")
      if package_id == owner_package_id:
        continue
      package = self._store.get("package", package_id) or {}
      coordinates = record.get("coordinates")
      resolved = (self._resolve_source(package_id, coordinates) if coordinates else {
          "text": None,
          "location": "unavailable"
      })
      attached.append({
          "symbol_id": dep_id,
          "qualified_name": record.get("qualified_name"),
          "summary": record.get("summary"),
          "package_id": package_id,
          "package_name": package.get("name"),
          "source_text": resolved["text"],
          "source_location": resolved["location"],
          "interpretation": _interpretation(record, package),
          "package": _package_block(package),
      })
    return attached
