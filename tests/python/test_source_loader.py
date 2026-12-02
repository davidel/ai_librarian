"""Tests for source acquisition: anchoring, pinning, manifest scan.

Everything runs offline: local packages are built in tmpdirs, and
remote targets use ``file://`` fixture repositories cloned by the same
shallow-clone machinery as production (no network access anywhere).
"""

import json
import os
import subprocess
import textwrap

import pytest

from ai_librarian.indexer.source_loader import (
    SourceLoadError,
    cleanup_loaded_source,
    gitignore_dirs,
    is_ignored_dir,
    load_source,
    parse_remote_target,
    tree_content_hash,
)

# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _write(root, relpath, content):
  full = os.path.join(root, *relpath.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(content)


def _make_py_package(root, name="mylib"):
  pkg = os.path.join(root, name)
  _write(pkg, f"{name}/__init__.py", "__version__ = '0.1'\n")
  _write(pkg, f"{name}/core.py", "def run():\n    return 1\n")
  _write(pkg, "pyproject.toml",
         f'[project]\nname = "{name}"\ndependencies = ["requests"]\n')
  return pkg


def _make_cpp_package(root, name="geom"):
  pkg = os.path.join(root, name)
  _write(pkg, "shape.hpp", "struct Shape {};\n")
  _write(pkg, "shape.cpp", '#include "shape.hpp"\n')
  _write(pkg, "CMakeLists.txt", f"project({name})\nfind_package(fmt)\n")
  return pkg


def _init_git(directory, message="init"):
  subprocess.run(
      ["git", "init", "--quiet", "--initial-branch", "main"],
      cwd=directory,
      check=True,
      capture_output=True,
  )
  subprocess.run(
      ["git", "-C", directory, "config", "user.email", "t@t.invalid"],
      check=True,
      capture_output=True,
  )
  subprocess.run(
      ["git", "-C", directory, "config", "user.name", "t"],
      check=True,
      capture_output=True,
  )
  subprocess.run(
      ["git", "-C", directory, "add", "."],
      check=True,
      capture_output=True,
  )
  subprocess.run(
      ["git", "-C", directory, "commit", "--quiet", "-m", message],
      check=True,
      capture_output=True,
  )


@pytest.fixture
def roots(tmp_path):
  (tmp_path / "A" / "B").mkdir(parents=True)
  return tmp_path / "A" / "B"


# ---------------------------------------------------------------------------
# URL parsing (pure)
# ---------------------------------------------------------------------------


def test_github_https_url_parses_to_portable_identity():
  remote = parse_remote_target("https://github.com/org/repo.git")
  assert remote["kind"] == "github"
  assert remote["identity_path"] == "org/repo"
  assert remote["clone_url"] == "https://github.com/org/repo.git"
  assert remote["base_url"] == "https://github.com/org/repo"
  assert remote["ref"] is None
  assert remote["repo_subpath"] == ""


def test_github_tree_url_anchors_subpath_and_ref():
  remote = parse_remote_target("https://github.com/org/repo/tree/v1.2/libs/math")
  assert remote["ref"] == "v1.2"
  assert remote["repo_subpath"] == "libs/math"
  assert remote["identity_path"] == "org/repo/libs/math"


def test_scp_style_github_target_normalizes_to_https():
  remote = parse_remote_target("git@github.com:org/repo.git")
  assert remote["clone_url"] == "https://github.com/org/repo.git"
  assert remote["identity_path"] == "org/repo"
  assert remote["kind"] == "github"


def test_ssh_url_downgrades_to_https_clone():
  remote = parse_remote_target("ssh://git@gitlab.example.com/grp/prj.git")
  assert remote["kind"] == "git_url"
  assert remote["clone_url"] == "https://gitlab.example.com/grp/prj.git"
  assert remote["identity_path"] == "grp/prj"


def test_url_ref_pinning_via_at_suffix():
  remote = parse_remote_target("https://gitlab.example.com/grp/prj@main")
  assert remote["ref"] == "main"
  assert remote["identity_path"] == "grp/prj"


def test_blob_urls_are_rejected():
  with pytest.raises(SourceLoadError, match="blob"):
    parse_remote_target("https://github.com/org/repo/blob/main/x.py")


def test_gitlab_blob_url_is_not_a_package_anchor():
  # Only GitHub tree anchoring is recognized; other hosts must not
  # accidentally treat arbitrary path segments as a subpath anchor.
  remote = parse_remote_target("https://gitlab.example.com/grp/prj/x/y")
  assert remote["repo_subpath"] == ""
  assert remote["identity_path"] == "grp/prj"


def test_single_segment_urls_are_rejected():
  with pytest.raises(SourceLoadError, match="owner"):
    parse_remote_target("https://github.com/justorg")


def test_local_looking_targets_are_not_urls():
  assert parse_remote_target("/A/B/C/D") is None
  assert parse_remote_target("mylib") is None


# ---------------------------------------------------------------------------
# Local acquisition
# ---------------------------------------------------------------------------


def test_local_package_is_trimmed_to_configured_root(roots, tmp_path):
  pkg = _make_py_package(roots, "cd")
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  assert loaded.package.package_id == "local:cd"
  assert loaded.package.root_folder_name == "cd"
  assert loaded.package.origin_type == "local"
  assert loaded.package.language == "python"
  assert loaded.temp_workspace is False


def test_local_relative_path_keeps_intermediate_directories(roots):
  pkg = _make_py_package(roots / "C" / "D", "deepest")
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  assert loaded.package.package_id == "local:C/D/deepest"


def test_longest_root_wins(roots, tmp_path):
  inner = tmp_path / "A" / "B" / "C"
  inner.mkdir(parents=True)
  pkg = _make_py_package(inner, "x")
  loaded = load_source(str(pkg), source_roots=[str(roots), str(inner)])
  assert loaded.package.package_id == "local:x"


def test_prefix_boundary_is_component_wise(roots):
  sibling = roots.parent / "BC"
  pkg = _make_py_package(sibling, "not-inside")
  with pytest.raises(SourceLoadError, match="below none of the configured"):
    load_source(str(pkg), source_roots=[str(roots)])


def test_local_outside_roots_fails_loudly(tmp_path):
  pkg = _make_py_package(tmp_path, "out")
  with pytest.raises(SourceLoadError, match="below none of the configured"):
    load_source(str(pkg), source_roots=["/nonexistent/root"])


def test_no_roots_configured_fails_with_guidance(tmp_path):
  pkg = _make_py_package(tmp_path, "anywhere")
  with pytest.raises(SourceLoadError, match="No source_roots configured"):
    load_source(str(pkg))


def test_missing_directory_is_rejected(tmp_path):
  with pytest.raises(SourceLoadError, match="Not an existing directory"):
    load_source(str(tmp_path / "nope"))


# ---------------------------------------------------------------------------
# Version pinning
# ---------------------------------------------------------------------------


def test_git_work_tree_version_is_commit_sha(roots):
  pkg = _make_py_package(roots, "gitted")
  _init_git(pkg)
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  assert len(loaded.package.version) == 40
  int(loaded.package.version, 16)  # hex SHA


def test_content_hash_version_when_no_git(roots):
  pkg = _make_py_package(roots, "plain")
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  assert loaded.package.version.startswith("sha256:")


def test_content_hash_is_sensitive_to_content_and_stable(roots):
  pkg = _make_py_package(roots, "hashed")
  before = tree_content_hash(pkg)
  _write(pkg, "extra.py", "x = 1\n")
  after = tree_content_hash(pkg)
  assert before != after
  assert after == tree_content_hash(pkg)


def test_content_hash_ignores_cache_and_bytecode(roots):
  pkg = _make_py_package(roots, "ignore")
  base = tree_content_hash(pkg)
  cache = os.path.join(pkg, "__pycache__")
  os.makedirs(cache, exist_ok=True)
  _write(cache, "core.cpython-313.pyc", "garbage")
  assert tree_content_hash(pkg) == base


def test_gitignore_dirs_parses_root_file(tmp_path):
  pkg = _make_py_package(str(tmp_path), "gitignore-parsed")
  _write(
      pkg, ".gitignore",
      textwrap.dedent("""\
      # comment line

      ignored-dir/
      /anchored-dir/
      *.tmpdir
      nested/sub/
      plainfile.txt
      """))
  assert gitignore_dirs(pkg) == {
      "ignored-dir": False,
      "anchored-dir": False,
      "*.tmpdir": True,
      "plainfile.txt": False,
  }


def test_gitignore_dirs_missing_file_is_empty(tmp_path):
  pkg = _make_py_package(str(tmp_path), "no-gitignore")
  assert gitignore_dirs(pkg) == {}


def test_is_ignored_dir_matches_names_and_patterns():
  gitignore = {"generated": False, "*.tmpdir": True}
  assert is_ignored_dir("generated", gitignore)
  assert is_ignored_dir("build.tmpdir", gitignore)
  assert not is_ignored_dir("generated.x", gitignore)
  assert not is_ignored_dir("src", gitignore)
  # Hardcoded volatile dirs stay ignored with no .gitignore at all.
  assert is_ignored_dir("__pycache__", {})
  assert is_ignored_dir("node_modules", {})
  assert not is_ignored_dir("src", {})


def test_content_hash_skips_gitignored_directory(roots):
  pkg = _make_py_package(roots, "gitignored")
  _write(pkg, ".gitignore", "generated/\n")
  base = tree_content_hash(pkg)
  _write(os.path.join(pkg, "generated"), "out.txt", "churn")
  assert tree_content_hash(pkg) == base
  # And the language census ignores it too (still a Python package).
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  assert loaded.package.language == "python"


# ---------------------------------------------------------------------------
# Remote acquisition via file:// fixture repositories
# ---------------------------------------------------------------------------


def _file_repo(tmp_path, name="fixture"):
  repo = tmp_path / name
  pkg = _make_py_package(str(repo), name)
  _init_git(str(repo))
  return str(repo), pkg


def test_file_url_clone_pins_commit_and_anchors(tmp_path):
  repo, pkg = _file_repo(tmp_path, "anchored")
  head = subprocess.run(
      ["git", "-C", repo, "rev-parse", "HEAD"],
      capture_output=True,
      text=True,
      check=True,
  ).stdout.strip()
  loaded = load_source(f"file://{repo}/tree/main/{os.path.basename(pkg)}",
                       git_allow_file_targets=True)
  try:
    assert loaded.package.version == head
    assert loaded.package.root_folder_name == "anchored"
    assert loaded.package.origin_type == "github" or loaded.package.origin_type == "git_url"
    assert loaded.package.repo_subpath == "anchored"
    assert loaded.package.language == "python"
    assert loaded.temp_workspace is True
    assert os.path.basename(loaded.workspace_path) == "anchored"
  finally:
    cleanup_loaded_source(loaded)
  assert not os.path.exists(loaded.workspace_path)


def test_file_url_whole_repo_clone(tmp_path):
  repo, pkg = _file_repo(tmp_path, "whole")
  loaded = load_source(f"file://{repo}", git_allow_file_targets=True)
  try:
    assert loaded.package.repo_subpath == ""
    assert loaded.package.root_folder_name == "whole"
    assert len(loaded.package.version) == 40
  finally:
    cleanup_loaded_source(loaded)


def test_file_url_unknown_subpath_fails_cleanly(tmp_path):
  repo, _ = _file_repo(tmp_path, "sub")
  with pytest.raises(SourceLoadError, match="not found"):
    load_source(f"file://{repo}/tree/main/nope", git_allow_file_targets=True)


def test_ref_pinned_clone_resolves_requested_ref(tmp_path):
  repo, pkg = _file_repo(tmp_path, "pinned")
  subprocess.run(
      ["git", "-C", repo, "branch", "stable"],
      check=True,
      capture_output=True,
  )
  loaded = load_source(f"file://{repo}@stable", git_allow_file_targets=True)
  try:
    head = subprocess.run(
        ["git", "-C", repo, "rev-parse", "stable"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert loaded.package.version == head
  finally:
    cleanup_loaded_source(loaded)


def test_file_url_default_rejected_unless_opted_in(tmp_path):
  """`file:` clones are opt-in (N-05): default policy rejects them."""
  repo, _ = _file_repo(tmp_path, "optin")
  with pytest.raises(SourceLoadError, match="git_allow_file_targets"):
    load_source(f"file://{repo}")
  loaded = load_source(f"file://{repo}", git_allow_file_targets=True)
  try:
    assert loaded.package.origin_type == "git_url"
  finally:
    cleanup_loaded_source(loaded)


def test_clone_host_allowlist_enforced(tmp_path):
  """Non-allowlisted clone hosts raise a `SourceLoadError` naming the
  config key; the wildcard and case-insensitive entry pass."""
  with pytest.raises(SourceLoadError, match="git_clone_hosts"):
    load_source("https://evil.example.com/org/repo.git", git_clone_hosts=["github.com"])
  with pytest.raises(SourceLoadError, match="git_clone_hosts"):
    load_source("git@github.com:org/repo.git", git_clone_hosts=["gitlab.com"])
  # Offline-safe proof the allowlist matched (case-insensitively): the
  # target must get *past* policy and fail at the network step instead
  # of raising the policy error.
  with pytest.raises(SourceLoadError, match="Cloning"):
    load_source("git@github.com:org/repo.git", git_clone_hosts=["GITHUB.COM"])


def test_clone_failure_reports_the_url(tmp_path):
  with pytest.raises(SourceLoadError, match="clone"):
    load_source("file:///nonexistent/repo/for/sure", git_allow_file_targets=True)


def test_unresolvable_network_host_fails_with_clear_error():
  if os.environ.get("AI_LIBRARIAN_ALLOW_NETWORK"):
    pytest.skip("network allowed by environment")
  with pytest.raises(SourceLoadError, match="clone"):
    load_source("https://invalid.invalid/a/b.git", git_clone_hosts=["*"])


def test_clone_workspace_is_removed_on_failure(tmp_path):
  leftovers = []
  import glob

  for candidate in glob.glob("/tmp/ai-librarian-src-*"):
    leftovers.append(candidate)
  with pytest.raises(SourceLoadError):
    load_source("file:///nonexistent/repo/for/sure", git_allow_file_targets=True)
  after = glob.glob("/tmp/ai-librarian-src-*")
  assert [p for p in after if p not in leftovers] == []


def test_git_clone_timeout_env_override(tmp_path, monkeypatch):
  """AI_LIBRARIAN_GIT_TIMEOUT_S retunes the budget handed to the clone
  subprocess, resolved at clone time; a deadline breach surfaces as a
  SourceLoadError ("timed out"). The subprocess is forced to expire so
  the wiring is proven without racing a real clock."""
  repo, _pkg = _file_repo(tmp_path, "slowclone")
  seen = {}
  real_run = subprocess.run

  def expiring_run(args, **kwargs):
    # Only the env-budgeted clone call is forced to expire; the short
    # git query calls run for real.
    if kwargs.get("timeout") in (1.0, 300.0):
      seen["timeout"] = kwargs.get("timeout")
      raise subprocess.TimeoutExpired(cmd=list(args), timeout=kwargs.get("timeout"))
    return real_run(args, **kwargs)

  monkeypatch.setattr(subprocess, "run", expiring_run)
  monkeypatch.setenv("AI_LIBRARIAN_GIT_TIMEOUT_S", "1")
  with pytest.raises(SourceLoadError, match="timed out"):
    load_source(f"file://{repo}", git_allow_file_targets=True)
  assert seen["timeout"] == 1.0
  # Unset falls back to the built-in 300s budget.
  monkeypatch.delenv("AI_LIBRARIAN_GIT_TIMEOUT_S")
  with pytest.raises(SourceLoadError, match="timed out"):
    load_source(f"file://{repo}", git_allow_file_targets=True)
  assert seen["timeout"] == 300.0


def test_git_timeout_env_rejects_garbage_before_any_process(monkeypatch):
  """A malformed or non-positive override fails the clone loudly — the
  check runs before any git subprocess, so even a bogus remote never
  spawns one."""
  for value in ("soon", "0", "-5"):
    monkeypatch.setenv("AI_LIBRARIAN_GIT_TIMEOUT_S", value)
    with pytest.raises(SourceLoadError, match="AI_LIBRARIAN_GIT_TIMEOUT_S"):
      load_source("https://github.com/org/repo.git")


# ---------------------------------------------------------------------------
# Manifest scan
# ---------------------------------------------------------------------------


def test_python_manifest_scan_reads_name_and_dependencies(roots):
  pkg = _make_py_package(roots, "scanned")
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  assert loaded.manifests[0].kind == "pyproject"
  assert loaded.manifests[0].project_name == "scanned"
  assert loaded.manifests[0].declared_dependencies == ("requests",)


def test_setup_py_is_parsed_without_execution(roots):
  pkg = roots / "static"
  _write(pkg, "setup.py", "setup(name='static', install_requires=['numpy>=1.2'])\n")
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  setup = next(m for m in loaded.manifests if m.kind == "setup_py")
  assert setup.project_name == "static"
  assert setup.declared_dependencies == ("numpy",)


def test_cpp_manifests_report_find_package_and_requires(roots):
  pkg = _make_cpp_package(roots, "cm")
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  kinds = {m.kind: m for m in loaded.manifests}
  assert kinds["cmake"].project_name == "cm"
  assert "fmt" in kinds["cmake"].declared_dependencies


def test_conan_and_vcpkg_dependencies_are_extracted(roots):
  pkg = roots / "cppdeps"
  _write(pkg, "conanfile.txt", "[requires]\nfmt/9.1.0\nboost/1.83.0\n")
  _write(pkg, "vcpkg.json",
         json.dumps({
             "name": "cppdeps",
             "dependencies": ["fmt", {
                 "name": "eigen3"
             }],
         }))
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  kinds = {m.kind: m for m in loaded.manifests}
  assert kinds["conanfile"].declared_dependencies == ("fmt", "boost")
  assert kinds["vcpkg"].project_name == "cppdeps"
  assert kinds["vcpkg"].declared_dependencies == ("fmt", "eigen3")


def test_malformed_manifest_does_not_abort_indexing(roots):
  pkg = roots / "broken"
  _write(pkg, "pyproject.toml", "not [ a valid toml file")
  _write(pkg, "vcpkg.json", "{ not json")
  _write(pkg, "pkg.py", "x = 1\n")
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  by_kind = {m.kind: m for m in loaded.manifests}
  assert by_kind["pyproject"].project_name is None
  assert by_kind["pyproject"].declared_dependencies == ()
  assert by_kind["vcpkg"].declared_dependencies == ()
  assert loaded.package.language == "python"  # census fallback


def test_makefile_and_readme_are_recorded_but_unparsed(roots):
  pkg = roots / "mk"
  _write(pkg, "Makefile", "all:\n\techo hi\n")
  _write(pkg, "README.md", "# hi\n")
  _write(pkg, "main.py", "x = 1\n")
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  kinds = [m.kind for m in loaded.manifests]
  assert "makefile" in kinds and "readme" in kinds
  for manifest in loaded.manifests:
    if manifest.kind in ("makefile", "readme"):
      assert manifest.project_name is None
      assert manifest.declared_dependencies == ()


# ---------------------------------------------------------------------------
# Language detection
# ---------------------------------------------------------------------------


def test_python_manifest_outranks_cmake_presence(roots):
  pkg = _make_py_package(roots, "mixed")
  _write(pkg, "CMakeLists.txt", "project(mixed)\n")
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  assert loaded.package.language == "python"


def test_census_picks_dominant_language(roots):
  pkg = roots / "mixedsrc"
  _write(pkg, "a.cpp", "int main() {}\n")
  _write(pkg, "b.hpp", "struct B {};\n")
  _write(pkg, "tiny.py", "x = 1\n")
  loaded = load_source(str(pkg), source_roots=[str(roots)])
  assert loaded.package.language == "cpp"


def test_unknown_language_fails_loudly(roots):
  pkg = roots / "emptyish"
  os.makedirs(pkg, exist_ok=True)
  with pytest.raises(SourceLoadError, match="Cannot determine the language"):
    load_source(str(pkg), source_roots=[str(roots)])
