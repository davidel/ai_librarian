"""`fetch_symbol_source`: resolve a symbol's source for agents.

Second half of the two-phase discovery protocol: after
`search_library` ranks candidates, this resolves the chosen symbol to
actual source. Resolution tries, in order:

1. **Local text** — the package was indexed from a user-declared root
   (``local:`` packages) and the file still exists: the definition span
   is read off disk.
2. **Viewer URL** — for remote-origin packages the tier-4 URL formula
   (``<base>/<version>/<repo_subpath>/<relative_path>#L<start>-L<end>``)
   is computed from package metadata stored at index time.
3. **Unavailable** — symbol not found in any configured root: returns
   an explicit `{"status": "unavailable"}` result so the agent knows
   the symbol exists in the index but its source cannot be located.

Data flow:

  store.get("symbol", symbol_id) -> record {package_id, qualified_name,
    signature, summary, relative_path, start_line, end_line, ast_hash}
  store.get("package", package_id) -> record {name, origin_type,
    repo_url, repo_subpath, root_folder_name}
  SourceCoordinate{package_id, version, relative_path, start_line,
    end_line, ast_hash} -> resolve_local() or resolve_url()

Why `SourceCoordinate`: it bundles everything needed to locate a
definition — package identity, file path, line span, and an AST hash
for change detection. The fetcher never guesses; every field comes
from what was persisted at index time.
   (``<base>/<version>/<repo_subpath>/<relative_path>`` plus host line
   anchors) points at the exact commit; agents with repo access can
   follow it.

`include_internal_deps` attaches depth-1 callees that live in *other*
indexed packages (the graph edges the indexer persisted), each resolved
with the same text-or-URL logic, so one call exposes the internal
dependency closure.
"""

import logging
import os

__all__ = ["SourceFetcher", "viewer_url"]

_LOG = logging.getLogger(__name__)


def viewer_url(repo_url, version, repo_subpath, relative_path, start_line, end_line):
  """Tier-4 viewer URL for a symbol span, or None when unavailable.

  ``repo_url`` is the loader's browser-style base (no ``.git``);
  ``version`` is the pinned commit for remote packages. Line anchors
  differ per host: ``#L1-L9`` (GitHub) vs ``#L1-9`` (GitLab); unknown
  hosts get the GitHub anchor, the de-facto default.
  """
  if not repo_url or not version:
    return None
  parts = [repo_url.rstrip("/"), version]
  if repo_subpath:
    parts.extend(repo_subpath.strip("/").split("/"))
  parts.extend(relative_path.split("/"))
  url = "/".join(part for part in parts if part)
  if "gitlab" in repo_url:
    return f"{url}#L{start_line}-{end_line}"
  return f"{url}#L{start_line}-L{end_line}"


def _read_span(path, start_line, end_line):
  """Read a 1-based inclusive line span; None on any IO failure."""
  try:
    with open(path, encoding="utf-8", errors="replace") as handle:
      lines = handle.readlines()
  except OSError as error:
    _LOG.warning("source read failed for %r: %s", path, error)
    return None
  if not lines or start_line > len(lines):
    return None
  return "".join(lines[start_line - 1:end_line])


class SourceFetcher:
  """Serving-side `fetch_symbol_source` over an IndexStore.

  Args:
    store: the shared IndexStore.
    source_roots: user-declared roots for local text resolution;
      empty disables local reads (URL-only mode).
    match_policy: `auto` (unique match resolves, ambiguity raises),
      `first_match` (first configured root wins), or `ask` (same
      resolution as auto; ambiguity is surfaced with the candidate
      paths in the error).
  """

  def __init__(self, store, source_roots=(), match_policy="auto"):
    self._store = store
    self._roots = [
        os.path.realpath(os.path.expanduser(root)) for root in source_roots if root
    ]
    self._policy = match_policy

  def fetch(self, symbol_id, include_internal_deps=False):
    """Resolve one symbol to text-or-URL (+ optional internal deps)."""
    record = self._store.get("symbol", symbol_id)
    if record is None or not record.get("coordinates"):
      raise LookupError(f"Unknown symbol_id {symbol_id!r}")
    coordinates = record["coordinates"]
    package = self._store.get("package", record.get("package_id")) or {}
    resolved = self._resolve_source(record.get("package_id"), coordinates, package)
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
        "source_url": resolved["url"],
        "source_location": resolved["location"],
    }
    if include_internal_deps:
      result["internal_deps"] = self._internal_deps(symbol_id, record.get("package_id"))
    return result

  # -- source resolution ------------------------------------------------

  def _resolve_source(self, package_id, coordinates, package):
    """Local text when a declared root holds the file, else the URL."""
    url = viewer_url(package.get("repo_url"), package.get("version"),
                     package.get("repo_subpath"), coordinates["relative_path"],
                     coordinates["start_line"], coordinates["end_line"])
    local = self._resolve_local_path(package_id, coordinates["relative_path"])
    if local is not None:
      text = _read_span(local, coordinates["start_line"], coordinates["end_line"])
      if text is not None:
        return {"text": text, "url": url, "location": "local"}
    if url is not None:
      return {"text": None, "url": url, "location": "url"}
    return {"text": None, "url": None, "location": "unavailable"}

  def _resolve_local_path(self, package_id, relative_path):
    """(package_id, rel_path) -> absolute file under a declared root.

    `package_id` is the loader's stable anchor: `local:<path>` where
    the path is relative to a configured source root (the loader
    raised loudly when indexing outside every declared root). Replaying
    that anchoring here keeps the moved-mount guarantee: the same
    declaration that produced the id must resolve it. `first_match`
    takes the first root (declaring order); any other policy on an
    ambiguous multi-root hit surfaces the candidates.
    """
    if not self._roots or not package_id.startswith("local:"):
      return None
    local_rel = package_id[len("local:"):]
    segments = local_rel.split("/") + list(relative_path.split("/"))
    segments = [seg for seg in segments if seg and seg != "."]
    if not segments:
      return None
    hits = []
    for root in self._roots:
      candidate = os.path.join(root, *segments)
      if os.path.isfile(candidate):
        hits.append(candidate)
    if not hits:
      return None
    if len(hits) == 1 or self._policy == "first_match":
      return hits[0]
    raise LookupError(f"{relative_path!r} of {package_id!r} resolves under several"
                      f" source roots: {hits} — trim `source_lookup_paths` or set"
                      " `lookup_paths.symbol` to `first_match`")

  # -- dependency closure ------------------------------------------------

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
        _LOG.warning("dependency %r of %r has no record; skipped", dep_id, symbol_id)
        continue
      package_id = record.get("package_id")
      if package_id == owner_package_id:
        continue
      package = self._store.get("package", package_id) or {}
      coordinates = record.get("coordinates")
      resolved = (self._resolve_source(package_id, coordinates, package)
                  if coordinates else {
                      "text": None,
                      "url": None,
                      "location": "unavailable"
                  })
      attached.append({
          "symbol_id": dep_id,
          "qualified_name": record.get("qualified_name"),
          "summary": record.get("summary"),
          "package_id": package_id,
          "package_name": package.get("name"),
          "source_text": resolved["text"],
          "source_url": resolved["url"],
          "source_location": resolved["location"],
      })
    return attached
