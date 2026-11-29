"""Tests for `fetch_symbol_source` (query/fetcher.py).

Local text is resolved against real files in tmp source roots; URL
shapes are asserted exactly. All seeding goes through public store
upserts; no `_`-prefixed internals.
"""

import os

import pytest

from ai_librarian.models import PackageRecord, SourceCoordinate, SymbolMetadata
from ai_librarian.query.fetcher import SourceFetcher, viewer_url
from ai_librarian.storage.sqlite_store import SQLiteIndexStore


def _package(package_id,
             name,
             origin_type="local",
             repo_url=None,
             repo_subpath="",
             version="v1"):
  return PackageRecord(package_id=package_id,
                       name=name,
                       version=version,
                       language="python",
                       origin_type=origin_type,
                       repo_url=repo_url,
                       root_folder_name=name,
                       repo_subpath=repo_subpath)


def _symbol(symbol_id,
            package_id,
            relative_path,
            start_line,
            end_line,
            name=None,
            summary="does the thing"):
  return SymbolMetadata(
      symbol_id=symbol_id,
      package_id=package_id,
      kind="function",
      qualified_name=name or symbol_id.rsplit("::", 1)[-1],
      signature=f"def {name or symbol_id}(): ...",
      summary=summary,
      parameters_desc={},
      coordinates=SourceCoordinate(package_id=package_id,
                                   version="v1",
                                   relative_path=relative_path,
                                   start_line=start_line,
                                   end_line=end_line,
                                   ast_hash=f"h-{symbol_id}"),
  )


def _write(root, relpath, content):
  full = os.path.join(root, *relpath.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(content)


# ---------------------------------------------------------------------------
# viewer_url
# ---------------------------------------------------------------------------


def test_viewer_url_github_shape():
  url = viewer_url("https://github.com/org/repo", "abc123", "src/lib", "core/engine.py",
                   5, 8)
  assert url == ("https://github.com/org/repo/abc123/src/lib/core/"
                 "engine.py#L5-L8")


def test_viewer_url_github_shape_without_subpath():
  url = viewer_url("https://github.com/org/repo", "abc123", "", "mod.py", 1, 1)
  assert url == "https://github.com/org/repo/abc123/mod.py#L1-L1"


def test_viewer_url_gitlab_line_anchor_differs():
  url = viewer_url("https://gitlab.com/org/repo", "abc123", "", "mod.py", 5, 8)
  assert url == "https://gitlab.com/org/repo/abc123/mod.py#L5-8"


def test_viewer_url_none_without_repo_url_or_version():
  assert viewer_url(None, "abc123", "", "m.py", 1, 2) is None
  assert viewer_url("https://github.com/o/r", "", "", "m.py", 1, 2) is None


# ---------------------------------------------------------------------------
# SourceFetcher
# ---------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
  s = SQLiteIndexStore(uri=str(tmp_path / "index.db"), embedding_dimension=8)
  yield s
  s.close()


def test_fetch_reads_local_text_from_declared_root(store, tmp_path):
  root = tmp_path / "code"
  _write(str(root), "mylib/mod.py", "line1\nline2\nline3\nline4\n")
  store.upsert_package(_package("local:mylib", "mylib"))
  store.upsert_symbol(
      _symbol("::compute", "local:mylib", "mod.py", 2, 3, name="compute"))
  fetcher = SourceFetcher(store, source_roots=[str(root)])
  result = fetcher.fetch("::compute")
  assert result["source_text"] == "line2\nline3\n"
  assert result["source_location"] == "local"
  assert result["source_url"] is None  # local package: no viewer URL
  assert result["package_name"] == "mylib"
  assert result["coordinates"] == {
      "relative_path": "mod.py",
      "start_line": 2,
      "end_line": 3,
  }


def test_fetch_url_fallback_for_remote_package(store):
  store.upsert_package(
      _package("github:org/repo",
               "repo",
               origin_type="github",
               repo_url="https://github.com/org/repo",
               repo_subpath="src/lib",
               version="abc123"))
  store.upsert_symbol(
      _symbol("github:org/repo::engine",
              "github:org/repo",
              "core/engine.py",
              5,
              8,
              name="engine"))
  fetcher = SourceFetcher(store)  # no roots: URL-only mode
  result = fetcher.fetch("github:org/repo::engine")
  assert result["source_text"] is None
  assert result["source_location"] == "url"
  assert result["source_url"] == ("https://github.com/org/repo/abc123/"
                                  "src/lib/core/engine.py#L5-L8")


def test_fetch_reports_unavailable_when_nothing_resolves(store, tmp_path):
  root = tmp_path / "code"
  root.mkdir()
  store.upsert_package(_package("local:mylib", "mylib"))
  store.upsert_symbol(
      _symbol("::compute", "local:mylib", "mod.py", 1, 2, name="compute"))
  fetcher = SourceFetcher(store, source_roots=[str(root)])
  result = fetcher.fetch("::compute")
  assert result["source_text"] is None
  assert result["source_url"] is None
  assert result["source_location"] == "unavailable"


def test_fetch_unknown_symbol_id_is_a_clean_error(store):
  fetcher = SourceFetcher(store)
  with pytest.raises(LookupError, match="unknown symbol_id"):
    fetcher.fetch("::nope")
  # Bookkeeping records (no coordinates) are equally unresolvable.
  store.set("symbol", "pkg:local:mylib:imports", {"raw": ["import x"]})
  with pytest.raises(LookupError, match="unknown symbol_id"):
    fetcher.fetch("pkg:local:mylib:imports")


def test_fetch_ambiguous_multi_root_hit_is_loud(store, tmp_path):
  first = tmp_path / "first"
  second = tmp_path / "second"
  for root in (first, second):
    _write(str(root), "mylib/mod.py", "line1\n")
  store.upsert_package(_package("local:mylib", "mylib"))
  store.upsert_symbol(
      _symbol("::compute", "local:mylib", "mod.py", 1, 1, name="compute"))
  fetcher = SourceFetcher(store, source_roots=[str(first), str(second)])
  with pytest.raises(LookupError, match="several"):
    fetcher.fetch("::compute")


def test_fetch_first_match_policy_takes_the_declared_order(store, tmp_path):
  first = tmp_path / "first"
  second = tmp_path / "second"
  _write(str(first), "mylib/mod.py", "first\n")
  _write(str(second), "mylib/mod.py", "second\n")
  store.upsert_package(_package("local:mylib", "mylib"))
  store.upsert_symbol(
      _symbol("::compute", "local:mylib", "mod.py", 1, 1, name="compute"))
  fetcher = SourceFetcher(store,
                          source_roots=[str(first), str(second)],
                          match_policy="first_match")
  result = fetcher.fetch("::compute")
  assert result["source_text"] == "first\n"


def test_fetch_include_internal_deps_attaches_cross_package_callees(store, tmp_path):
  root = tmp_path / "code"
  _write(str(root), "pkg_b/callee.py", "l1\nl2\nl3\n")
  store.upsert_package(_package("local:pkg_a", "pkg_a"))
  store.upsert_package(_package("local:pkg_b", "pkg_b"))
  # Caller depends on an intra-package sibling (must be excluded) and
  # a cross-package callee (must be attached with resolved source).
  store.upsert_symbol(_symbol("::caller", "local:pkg_a", "main.py", 1, 2,
                              name="caller"),
                      dependencies=["::sibling", "::callee"])
  store.upsert_symbol(
      _symbol("::sibling", "local:pkg_a", "main.py", 4, 5, name="sibling"))
  store.upsert_symbol(
      _symbol("::callee", "local:pkg_b", "callee.py", 2, 3, name="callee"))
  fetcher = SourceFetcher(store, source_roots=[str(root)])
  result = fetcher.fetch("::caller", include_internal_deps=True)
  assert len(result["internal_deps"]) == 1
  dep = result["internal_deps"][0]
  assert dep["symbol_id"] == "::callee"
  assert dep["package_name"] == "pkg_b"
  assert dep["source_text"] == "l2\nl3\n"
  assert dep["source_location"] == "local"


def test_fetch_internal_deps_survive_missing_and_remote_dep(store):
  store.upsert_package(_package("local:pkg_a", "pkg_a"))
  store.upsert_package(
      _package("github:org/repo",
               "repo",
               origin_type="github",
               repo_url="https://github.com/org/repo",
               version="abc123"))
  store.upsert_symbol(_symbol("::caller", "local:pkg_a", "main.py", 1, 2,
                              name="caller"),
                      dependencies=["::ghost", "github:org/repo::remote_fn"])
  store.upsert_symbol(
      _symbol("github:org/repo::remote_fn",
              "github:org/repo",
              "mod.py",
              1,
              4,
              name="remote_fn"))
  fetcher = SourceFetcher(store)
  result = fetcher.fetch("::caller", include_internal_deps=True)
  assert len(result["internal_deps"]) == 1
  dep = result["internal_deps"][0]
  assert dep["symbol_id"] == "github:org/repo::remote_fn"
  assert dep["source_text"] is None
  assert dep["source_location"] == "url"
  assert dep["source_url"].endswith("abc123/mod.py#L1-L4")
