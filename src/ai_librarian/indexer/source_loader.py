"""Source acquisition: turn a local path or git URL into an indexable tree.

The loader is the only component that knows how to acquire source; every
downstream stage (parsing, summarization, persistence) works on a plain
filesystem directory plus the identity record produced here.

Data flow:

  target string -> parse_remote_target() -> (kind, identity_path) or None
    - If target is a remote spec (github:org/repo, git+https://..., etc.):
      parse the spec, return remote identity
    - If target is a local path: return None (falls through to root scan)

  Remote -> git clone into temp workspace -> LoadedSource
    {package metadata, source files, manifests, workspace_path}

  Local -> scan config.source_lookup_paths for the target
    -> relative path under root -> LoadedSource

Portability model:

  A package is identified by (protocol, relative_path) where
  relative_path is anchored at a *user-declared* root, never at a
  machine-specific prefix:

  * github:org/repo[/subpath] -> protocol=github, relative_path=subpath
  * local:/abs/path[/subpath] -> protocol=local, relative_path=subpath
  * file path under a source lookup root -> protocol=local,
    relative_path=path relative to that root

  This means the same package indexed on two different machines
  (different home directories) produces the same package_id, so
  the index is portable across environments.

Language detection: census file extensions by language, pick the
dominant one. If no .py/.cpp/.hpp sources exist, raise SourceLoadError
— the pipeline can't index a package with no parseable source.

A package is identified by ``(protocol, relative_path)`` where
``relative_path`` is anchored at a *user-declared* root, never at a
machine-specific prefix:

* ``github:org/repo[/sub/path]`` — a GitHub checkout, optionally anchored
  at a subdirectory (``/tree/<ref>/<sub>`` URLs).
* ``git:<host>/<path>`` — any other git URL (GitLab, self-hosted, ...),
  optionally pinned with a trailing ``@<ref>``.
* ``local:<path-below-a-configured-root>`` — e.g. user root ``/A/B`` and
  target ``/A/B/C/D`` give ``local:C/D``.

This is what makes a moved mount harmless: when ``/A/B`` is relocated to
``/X/Y``, only the configured root changes; ``local:C/D`` — and therefore
the package id and every stored coordinate — keeps resolving.

Version pinning
---------------

``version`` is the git commit SHA when the tree lives inside a git
repository (or was cloned from one), else a deterministic SHA-256 over
the tree's file contents. Downstream stages must treat it as opaque.

Manifest scan
-------------

The loader never executes manifest files. ``setup.py`` is read through
the ``ast`` module (a call-keyword lookup, no evaluation); the rest are
parsed with dedicated readers. Scan results feed InstallSpec generation,
which still re-verifies every claim deterministically — the scan is
evidence, not instruction.
"""

import ast
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import namedtuple
from urllib.parse import urlparse

from ai_librarian.indexer.errors import SourceLoadError
from ai_librarian.models import PackageRecord
from ai_librarian.parsing.language_registry import (
    adapter_classes,
    adapter_for_language,
    ensure_registered,
)

__all__ = [
    "ManifestInfo",
    "LoadedSource",
    "SourceLoadError",  # re-exported: canonical definition in indexer.errors
    "STORED_MANIFEST_PATHS",
    "load_source",
    "loaded_source",
    "cleanup_loaded_source",
    "parse_remote_target",
    "tree_content_hash",
    "gitignore_dirs",
    "is_ignored_dir",
]
# SourceLoadError: canonical definition in indexer.errors, re-exported
# here for import-path stability (acquisition raises it).

#: One manifest file found at the package root.
#: the package root; ``kind`` is one of MANIFEST_KINDS. ``project_name``
#: and ``declared_dependencies`` carry only what a deterministic reader
#: could honestly extract (never invented, empty when absent).
#: ``cmake_targets`` holds linkable CMake target names in wire form,
#: ``script_names`` maps console entry-point names to ``module:func``
#: targets, and ``import_hints`` carries manifest-declared import
#: roots worth cross-checking against the tree (sorted tuples;
#: empties when the manifest says nothing usable).
#: ``declared_repositories`` maps a declared dependency name to the
#: repository URL its manifest states (CMake ``FetchContent_Declare``
#: ``GIT_REPOSITORY`` only, today); discovery uses it to propose a
#: git provider with that exact URL instead of a nameless probe.
ManifestInfo = namedtuple(
    "ManifestInfo",
    [
        "path", "kind", "project_name", "declared_dependencies", "cmake_targets",
        "script_names", "import_hints", "declared_repositories"
    ],
)
ManifestInfo.__new__.__defaults__ = (None, (), (), {}, {})

#: Directories excluded from tree hashing (and from the language census):
#: volatile or tool-owned content must not shift a content-hash version.
#: Merged with the package root's `.gitignore` (see `gitignore_dirs`).
_IGNORED_DIRS = frozenset([
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    "build",
    "dist",
    ".pytest_cache",
    ".mypy_cache",
    ".hypothesis",
    ".ruff_cache",
    # compile_commands.json configure scratch (parsing/compile_db.py):
    # normally removed after generation, but a crashed run must never
    # leak cmake configure artifacts into the index or the tree hash.
    ".compile-db-scratch",
])

#: Git metacharacters that make a `.gitignore` line a *pattern* rather
#: than a plain directory name — the fast path in `gitignore_dirs`.
_GITIGNORE_PATTERN_CHARS = frozenset("*?[]!")


def gitignore_dirs(package_root):
  """Directory names to skip, from `<package_root>/.gitignore` (may be {}).

  Supports the subset of `.gitignore` syntax that names directories:
  blank lines, `#` comments, a trailing `/` (kept — the name itself is
  returned), a leading `/` (anchored at the root, still matched by bare
  name since walks are relative to the root) and `*`/`?`/`[...]` glob
  patterns (matched with `fnmatch`). Negation (`!`) is not supported:
  such lines are skipped, so a re-included directory still gets indexed
  rather than being dropped. Only the package root's file is read —
  nested `.gitignore` files are deliberately not merged, matching v1's
  "one root, one tree" identity model.
  """
  ignore = {}
  path = os.path.join(package_root, ".gitignore")
  try:
    with open(path, encoding="utf-8") as handle:
      lines = handle.read().splitlines()
  except OSError:
    return ignore
  for line in lines:
    line = line.strip()
    if not line or line.startswith("#"):
      continue
    if line.startswith("!"):
      continue  # negation unsupported; the walk then *indexes* the dir,
      # never silently drops user content
    if line.startswith("/"):
      line = line[1:]
    if line.endswith("/"):
      line = line[:-1]
    if not line or "/" in line:
      continue  # nested paths and file rules don't prune whole directories
    if any(ch in _GITIGNORE_PATTERN_CHARS for ch in line):
      ignore[line] = True  # fnmatch pattern
    else:
      ignore[line] = False  # plain name
  return ignore


def is_ignored_dir(name, gitignore):
  """Walk filter: `_IGNORED_DIRS` membership plus a `.gitignore` hit.

  `gitignore` maps each parsed rule to whether it carries glob
  metacharacters (True → `fnmatch` against the directory name; False →
  exact name match).
  """
  if name in _IGNORED_DIRS:
    return True
  for rule, is_pattern in gitignore.items():
    if is_pattern:
      if fnmatch.fnmatchcase(name, rule):
        return True
    elif name == rule:
      return True
  return False


_IGNORED_SUFFIXES = (".pyc", ".pyo")


def _manifest_kinds_by_language():
  """Which parsed manifest kinds signal which language.

  Each adapter's ``MANIFEST_KINDS`` is the single source of truth;
  this folds those declarations into the loader's view over the
  registered adapters, in registration order (Python before C++ --
  see ``parsing.language_registry``). Built lazily, never at module scope:
  this module may be imported (``cli.py``) before any bootstrap has
  populated the registry, and ensuring registration here makes the
  fold independent of import order at every call site.

  Returns:
    dict: ``{language_tag: MANIFEST_KINDS tuple}`` in registration
    order.
  """
  ensure_registered()
  return {
      adapter_cls.LANGUAGE_NAME: adapter_cls.MANIFEST_KINDS
      for adapter_cls in adapter_classes()
  }


#: Longest manifest filename wins per kind; checked at the package root.
_MANIFEST_FILES = (
    ("pyproject.toml", "pyproject"),
    ("setup.py", "setup_py"),
    ("CMakeLists.txt", "cmake"),
    ("conanfile.txt", "conanfile"),
    ("vcpkg.json", "vcpkg"),
    ("package.json", "package_json"),
    ("Cargo.toml", "cargo_toml"),
    ("go.mod", "go_mod"),
    ("Makefile", "makefile"),
    ("README.md", "readme"),
)

#: Manifest files whose raw text is stored in the index. Makefile and
#: README.md remain unscanned for source facts and are not stored.
STORED_MANIFEST_PATHS = (
    "pyproject.toml",
    "setup.py",
    "CMakeLists.txt",
    "conanfile.txt",
    "vcpkg.json",
    "package.json",
    "go.mod",
)

#: Short git query wall time; init/remote-add/fetch of a pinned SHA is
#: fast, only the clone itself needs the longer budget below.
_GIT_QUERY_TIMEOUT_SECONDS = 30

#: Longest git clone/fetch wall time in seconds; resolved at clone
#: time from AI_LIBRARIAN_GIT_TIMEOUT_S so a deployment can retune it
#: without code changes. Malformed or non-positive values fail the
#: clone loudly at the point of use.
_GIT_TIMEOUT_SECONDS = 300


def _git_timeout_seconds():
  raw = os.getenv("AI_LIBRARIAN_GIT_TIMEOUT_S", "")
  if raw == "":
    return _GIT_TIMEOUT_SECONDS
  try:
    value = float(raw)
  except ValueError:
    raise SourceLoadError(
        f"Invalid float for AI_LIBRARIAN_GIT_TIMEOUT_S: {raw!r}") from None
  if value <= 0:
    raise SourceLoadError(f"The AI_LIBRARIAN_GIT_TIMEOUT_S must be positive: {raw!r}")
  return value


def _store_manifests(store, package_id, package_root, manifests):
  """Store in-scope manifest texts in the index."""
  stored_paths = set(STORED_MANIFEST_PATHS)
  for manifest in manifests:
    if manifest.path not in stored_paths:
      continue
    text = _read_text(os.path.join(package_root, manifest.path))
    store.put_file(package_id, manifest.path, text)


def load_source(target,
                source_roots=(),
                git_clone_hosts=("*",),
                git_allow_file_targets=False,
                *,
                store):
  """Acquire a package source tree from a local path or git URL.

  Args:
    target: An existing local directory path, or a ``github:``-style
      HTTPS URL (optionally with ``/tree/<ref>[/<sub>]`` anchoring), or
      any git URL (optionally ``@<ref>``-pinned).
    source_roots: User-declared local roots; a local target must sit
      below one of them (longest-prefix match) to get a portable
      ``relative_path``.
    git_clone_hosts: Allowlist of clone hosts; the wildcard ``*``
      permits any host. A git URL targeting any other host raises
      `SourceLoadError` naming the `git_clone_hosts` config key.
    git_allow_file_targets: Opt-in switch for ``file:`` URLs (local
      filesystem clones). Off by default so agent-supplied targets
      cannot point the clone step at arbitrary local paths.
    store: Index store receiving in-scope manifest texts under the
      package identity. Required: acquisition always persists what it
      reads, so the index stays self-contained.

  Returns:
    LoadedSource: identity record (a validated PackageRecord), the
    absolute workspace path holding the package root, the discovered
    manifests, and whether the workspace is a temporary clone the caller
    must discard.

  Raises:
    SourceLoadError: The target is neither an existing directory nor a
      supported URL, a local target matches no configured root, a remote
      cannot be cloned or pinned, or the language cannot be determined.
  """
  if not isinstance(target, str) or not target.strip():
    raise SourceLoadError("Target must be a non-empty string")
  target = os.path.expanduser(target.strip())
  remote = parse_remote_target(target)
  if remote is not None:
    _check_remote_policy(remote, git_clone_hosts, git_allow_file_targets)
    return _load_remote(remote, store=store)
  return _load_local(target, tuple(source_roots), store=store)


def cleanup_loaded_source(loaded):
  """Discard a temporary clone workspace; local workspaces are kept."""
  if loaded.temp_workspace:
    shutil.rmtree(loaded.workspace_path, ignore_errors=True)


@contextlib.contextmanager
def loaded_source(target,
                  source_roots=(),
                  git_clone_hosts=("*",),
                  git_allow_file_targets=False,
                  *,
                  store):
  """`load_source` plus guaranteed cleanup, in one step.

  Yields the acquired `LoadedSource`; on block exit — normal or via an
  exception — the temporary clone (if any) is discarded exactly once.
  A `load_source` failure propagates with nothing to clean up. Use
  this instead of manual load/cleanup pairs so ownership of the
  workspace is never split across call frames.
  """
  loaded = load_source(target,
                       source_roots=source_roots,
                       git_clone_hosts=git_clone_hosts,
                       git_allow_file_targets=git_allow_file_targets,
                       store=store)
  try:
    yield loaded
  finally:
    cleanup_loaded_source(loaded)


class LoadedSource(
    namedtuple(
        "LoadedSourceBase",
        [
            "package",  # models.PackageRecord (identity + anchors)
            "workspace_path",  # absolute path of the package root
            "manifests",  # tuple[ManifestInfo] at the package root
            "temp_workspace",  # True when workspace_path is a tmp clone
        ],
    )):
  """Result of acquiring one package's source."""
  __slots__ = ()


def _check_remote_policy(remote, git_clone_hosts, git_allow_file_targets):
  """Acquisition guardrails (N-05): clone-host allowlist + `file:` opt-in.

  `parse_remote_target` is policy-free (the CLI also calls it to derive
  a failed run's package id); the guard sits on the acquisition seam so
  an agent-invented target cannot point the clone step at an arbitrary
  host or local path.
  """
  if remote["clone_url"].startswith("file:"):
    if not git_allow_file_targets:
      raise SourceLoadError(
          "file: clone targets are disabled; set git_allow_file_targets: "
          "true to opt in")
    return
  host = (remote["host"] or "").lower()
  if "*" in git_clone_hosts:
    return
  if host not in {h.lower() for h in git_clone_hosts}:
    raise SourceLoadError(
        f"clone host {host!r} is not in the git_clone_hosts allowlist")


_REMOTE_SCHEMES = ("http", "https", "ssh", "git", "file")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def parse_remote_target(target):
  """Parse a URL-shaped target into a normalized remote descriptor.

  Returns None when ``target`` does not look like a URL (the caller then
  treats it as a local path). Descriptor fields:

  * ``kind``: ``"github"`` or ``"git_url"``.
  * ``clone_url``: URL to clone (SSH shortened forms normalized to
    HTTPS, ``.git`` kept — some hosts require it).
  * ``base_url``: browser-style base without ``.git`` for tier-4 URL
    construction (``<base>/<version>/<repo_subpath>/<relative_path>``).
  * ``ref``: branch/tag/SHA to pin, or None for the remote default.
  * ``repo_subpath``: in-repo anchoring path, "" for the whole repo.
  * ``identity_path``: stable path below the protocol that the package
    id is built from (``org/repo[/sub]``).
  """
  if "://" not in target and not target.startswith("git@"):
    return None
  if target.startswith("git@"):
    # git@github.com:org/repo.git -> https://github.com/org/repo.git
    scp_host, _, path = target.partition(":")
    if not scp_host.endswith(".com") and "." not in scp_host.split("@")[-1]:
      raise SourceLoadError(f"Unrecognized scp-style git target: {target!r}")
    host = scp_host.split("@")[-1]
    target = f"https://{host}/{path}"

  parsed = urlparse(target)
  if parsed.scheme not in _REMOTE_SCHEMES:
    raise SourceLoadError(f"Unsupported URL scheme in {target!r}")

  ref = None
  repo_subpath = ""
  path = parsed.path
  # Trailing ``@<ref>`` pins the clone; applies to every URL scheme
  # (fixture file:// repos use it too).
  if "@" in path.split("/")[-1]:
    path, _, ref = path.rpartition("@")
    ref = ref or None

  had_git = path.endswith(".git")

  host = (parsed.hostname or "").lower()
  is_github = parsed.netloc == "github.com"
  segments = [s for s in path.split("/") if s]
  if parsed.scheme == "file":
    path, identity_path, tree_ref, repo_subpath = _file_identity(path)
    ref = ref or tree_ref
  elif len(segments) < 2:
    raise SourceLoadError(f"Git URL must include <host>/<owner>/<repo>: {target!r}")
  else:
    if segments[0] == "github.com":
      # scheme://github.com/... (host inside path) — normalize.
      segments = segments[1:]
    # ".git" is a clone-transport suffix, not part of the identity.
    segments[1] = re.sub(r"\.git$", "", segments[1])
    identity_path = "/".join(segments[:2])
    if len(segments) >= 4 and segments[2] in ("tree", "blob"):
      # ``/tree/<ref>[/<sub>]`` anchors the package at a subdirectory
      # of the repo; ``blob`` URLs point at single files and are never
      # package anchors.
      if segments[2] == "blob":
        raise SourceLoadError(
            "A file-blob URL is not a package anchor; use /tree/<ref>/..."
            f" in {target!r}")
      ref = segments[3] if ref is None else ref
      repo_subpath = "/".join(s for s in segments[4:] if s)
      if ".." in repo_subpath.split("/"):
        raise SourceLoadError(f"The subpath must not traverse up: {target!r}")
      identity_path = "/".join(segments[:2] + segments[4:])
    elif is_github and len(segments) > 2:
      # org/repo/<unknown>/... — not an anchoring form we accept.
      raise SourceLoadError(f"Unexpected GitHub URL shape (use the repo root or "
                            f"/tree/<ref>/<sub>): {target!r}")

  clone_url = _clone_url(parsed, segments, path, had_git)
  base_url = re.sub(r"\.git$", "", clone_url)

  return {
      "kind": "github" if is_github else "git_url",
      "clone_url": clone_url,
      "base_url": base_url,
      "ref": ref,
      "repo_subpath": repo_subpath,
      "identity_path": identity_path,
      "host": host,
  }


def _file_identity(path):
  """Split a ``file://`` path into (path, identity, tree ref, subpath).

  A file URL has no owner/repo structure: the whole path is the
  repository, so ``/tree/<ref>[/<sub>]`` anchoring is located at the
  last occurrence of the separator.
  """
  before, sep, after = path.rpartition("/tree/")
  if not sep:
    return path, path.lstrip("/"), None, ""
  head, _, tail = after.partition("/")
  identity = before.lstrip("/") + (f"/{tail}" if tail else "")
  return before, identity, head, tail


def _clone_url(parsed, segments, path, had_git):
  """Build the clone URL for a parsed remote target."""
  if parsed.scheme == "file":
    return f"file://{path}"
  owner_repo = "/".join(segments[:2])
  suffix = ".git" if had_git else ""
  if parsed.scheme == "ssh" and "@" in (parsed.netloc or ""):
    # ssh://git@host/path -> https://host/path (credentials-free).
    return (f"https://{parsed.netloc.split('@')[-1]}/{owner_repo}"
            f"{suffix}")
  return f"{parsed.scheme}://{parsed.netloc}/{owner_repo}{suffix}"


def _load_local(directory, source_roots, store):
  if not os.path.isdir(directory):
    raise SourceLoadError(f"Not an existing directory: {directory!r}")
  real = os.path.realpath(directory)
  relative_path = _trim_to_configured_root(real, source_roots)
  package_id = f"local:{relative_path}"
  root_folder_name = os.path.basename(relative_path.rstrip("/")) or relative_path
  version = _local_version(real)
  manifests = _scan_manifests(real)
  languages = _detect_languages(real, manifests)
  facts = _derive_package_facts(real, manifests, languages)
  package = PackageRecord(
      package_id=package_id,
      name=root_folder_name,
      version=version,
      language=languages[0],
      languages=languages,
      origin_type="local",
      root_folder_name=root_folder_name,
      **facts,
  )
  _store_manifests(store, package_id, real, manifests)
  return LoadedSource(
      package=package,
      workspace_path=real,
      manifests=manifests,
      temp_workspace=False,
  )


def _trim_to_configured_root(real_path, source_roots):
  """Longest-prefix match of the real path against configured roots.

  Matching happens on whole path components, so root ``/A/B`` trims
  ``/A/B/C/D`` to ``C/D`` but does *not* match ``/A/BC``. Paths outside
  every root fail loudly: silently anchoring at the filesystem root
  would break the moved-mount guarantee.
  """
  if not source_roots:
    raise SourceLoadError(f"No source_roots configured; cannot anchor {real_path!r} — "
                          "add its parent root to source_lookup_paths")
  best = None
  for root in source_roots:
    root_real = os.path.realpath(os.path.expanduser(root))
    candidate = os.path.relpath(real_path, root_real)
    if candidate.startswith("..") or os.path.isabs(candidate):
      continue
    if best is None or len(root_real) > len(best[0]):
      best = (root_real, candidate)
  if best is None:
    raise SourceLoadError(f"{real_path!r} sits below none of the configured roots "
                          f"{list(source_roots)!r} — add a root that contains it")
  return best[1].replace(os.sep, "/")


def _local_version(directory):
  """Commit SHA when inside a git work tree, else a content hash."""
  try:
    proc = subprocess.run(
        ["git", "-C", directory, "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return proc.stdout.strip()
  except (subprocess.SubprocessError, OSError):
    return tree_content_hash(directory)


def tree_content_hash(directory):
  """Deterministic SHA-256 over the tree's file names and contents.

  Sorted relative paths make the digest independent of directory
  iteration order across machines; ignored directories and bytecode
  keep tool churn out of the identity.
  """
  digest = hashlib.sha256()
  entries = []
  gitignore = gitignore_dirs(directory)
  for current, dirs, files in os.walk(directory):
    dirs[:] = sorted(d for d in dirs if not is_ignored_dir(d, gitignore))
    for name in sorted(files):
      if name.endswith(_IGNORED_SUFFIXES):
        continue
      full = os.path.join(current, name)
      rel = os.path.relpath(full, directory).replace(os.sep, "/")
      entries.append((rel, full))
  for rel, full in sorted(entries):
    digest.update(rel.encode("utf-8"))
    digest.update(b"\0")
    with open(full, "rb") as handle:
      while True:
        chunk = handle.read(1 << 20)
        if not chunk:
          break
        digest.update(chunk)
    digest.update(b"\0")
  return "sha256:" + digest.hexdigest()


def _load_remote(remote, store):
  workspace_base = tempfile.mkdtemp(prefix="ai-librarian-src-")
  clone_dir = os.path.join(workspace_base, "repo")
  try:
    _clone(remote, clone_dir)
    commit = _git_output(["rev-parse", "HEAD"], cwd=clone_dir)
    package_root = clone_dir
    if remote["repo_subpath"]:
      package_root = os.path.join(clone_dir, *remote["repo_subpath"].split("/"))
      if not os.path.isdir(package_root):
        raise SourceLoadError(
            f"Anchored subpath {remote['repo_subpath']!r} not found in "
            f"{remote['clone_url']!r}")
    manifests = _scan_manifests(package_root)
    languages = _detect_languages(package_root, manifests)
    facts = _derive_package_facts(package_root, manifests, languages)
    package_id = f"{remote['kind']}:{remote['identity_path']}"
    root_folder_name = (remote["repo_subpath"].rpartition("/")[2]
                        if remote["repo_subpath"] else
                        remote["identity_path"].rpartition("/")[2])
    package = PackageRecord(
        package_id=package_id,
        name=root_folder_name,
        version=commit,
        language=languages[0],
        languages=languages,
        origin_type=remote["kind"],
        repo_url=remote["base_url"],
        root_folder_name=root_folder_name,
        repo_subpath=remote["repo_subpath"],
        **facts,
    )
    _store_manifests(store, package_id, package_root, manifests)
  except BaseException:
    shutil.rmtree(workspace_base, ignore_errors=True)
    raise
  return LoadedSource(
      package=package,
      workspace_path=package_root,
      manifests=manifests,
      temp_workspace=True,
  )


def _clone(remote, clone_dir):
  """Shallow clone pinned to ``ref``; exact SHAs use the fetch form."""
  url = remote["clone_url"]
  ref = remote["ref"]
  if ref and _SHA_RE.match(ref):
    _git_output(["init", "--quiet", clone_dir])
    _git_output(["remote", "add", "origin", url], cwd=clone_dir)
    _git_output(["fetch", "--depth", "1", "--quiet", "origin", ref], cwd=clone_dir)
    _git_output(["checkout", "--quiet", "FETCH_HEAD"], cwd=clone_dir)
    return
  args = ["clone", "--quiet", "--depth", "1"]
  if ref:
    args += ["--branch", ref]
  args += [url, clone_dir]
  try:
    _git_output(args, timeout=_git_timeout_seconds())
  except SourceLoadError as error:
    raise SourceLoadError(f"Cloning {url!r} failed: {error}") from error


def _git_output(args, cwd=None, timeout=_GIT_QUERY_TIMEOUT_SECONDS):
  try:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
  except (subprocess.SubprocessError, OSError) as error:
    raise SourceLoadError(f"Git {' '.join(args)} failed: {error}") from error
  if proc.returncode != 0:
    raise SourceLoadError(f"Git {' '.join(args)} failed: {proc.stderr.strip()}")
  return proc.stdout.strip()


def _scan_manifests(package_root):
  found = []
  for filename, kind in _MANIFEST_FILES:
    full = os.path.join(package_root, filename)
    if not os.path.isfile(full):
      continue
    reader = _MANIFEST_READERS[kind]
    try:
      facts = reader(full)
    except (OSError, ValueError, SyntaxError, KeyError, json.JSONDecodeError,
            AttributeError, IndexError) as error:
      # A malformed manifest must not abort indexing; generation later
      # re-reads it and validation distrusts anything unverifiable.
      facts = _ManifestFacts()
      del error  # recorded by the caller through kind-level absence
    found.append(
        ManifestInfo(
            path=filename,
            kind=kind,
            project_name=facts.project_name,
            declared_dependencies=facts.declared_dependencies,
            cmake_targets=facts.cmake_targets,
            script_names=dict(facts.script_names),
            import_hints=tuple(facts.import_hints),
            declared_repositories=dict(facts.declared_repositories),
        ))
  return tuple(found)


class _ManifestFacts(
    namedtuple(
        "_ManifestFactsBase",
        [
            "project_name",
            "declared_dependencies",
            "cmake_targets",
            "script_names",
            "import_hints",
            "declared_repositories",
        ],
    )):
  """Everything one manifest reader could honestly extract."""
  __slots__ = ()

  def __new__(cls,
              project_name=None,
              declared_dependencies=(),
              cmake_targets=(),
              script_names=None,
              import_hints=(),
              declared_repositories=None):
    return super().__new__(
        cls,
        project_name,
        _dedup(declared_dependencies),
        tuple(cmake_targets),
        dict(script_names or {}),
        tuple(import_hints),
        dict(declared_repositories or {}),
    )


def _read_pyproject(path):
  import tomllib
  with open(path, "rb") as handle:
    data = tomllib.load(handle)
  project = data.get("project") or {}
  name = project.get("name")
  deps = [_normalize_pep508(dep) for dep in (project.get("dependencies") or [])]
  poetry_deps = ((data.get("tool") or {}).get("poetry") or {}).get("dependencies") or {}
  deps.extend(_normalize_pep508(key) for key in poetry_deps if key != "python")
  scripts_raw = project.get("scripts") or {}
  scripts = {}
  if isinstance(scripts_raw, dict):
    scripts = {
        key: value
        for key, value in scripts_raw.items()
        if isinstance(key, str) and isinstance(value, str) and value
    }
  hints = _pyproject_import_hints(data.get("tool") or {})
  return _ManifestFacts(project_name=name,
                        declared_dependencies=deps,
                        script_names=scripts,
                        import_hints=hints)


def _pyproject_import_hints(tool):
  """Declared import roots from `[tool.setuptools]`/`[tool.poetry]`.

  Each hint is ``"<root>"`` at the tree root or ``"<prefix>/<root>"``
  under a `package-dir` prefix. Only constants are trusted.
  """
  setuptools = tool.get("setuptools") or {}
  package_dir = setuptools.get("package-dir")
  prefix = ""
  if isinstance(package_dir, dict) and isinstance(package_dir.get(""), str):
    prefix = package_dir[""].rstrip("/")
  packages = setuptools.get("packages")
  if isinstance(packages, list):
    roots = []
    for declared in packages:
      if isinstance(declared, str) and declared:
        top = declared.split(".")[0]
        roots.append(f"{prefix}/{top}" if prefix else top)
    return roots
  if prefix:
    return [prefix]
  poetry = tool.get("poetry") or {}
  poetry_packages = poetry.get("packages")
  if isinstance(poetry_packages, list):
    roots = []
    for entry in poetry_packages:
      if isinstance(entry, dict) and isinstance(entry.get("include"), str):
        roots.append(entry["include"].split(".")[0])
    return roots
  return []


def _read_setup_py(path):
  """Extract ``setup(name=..., install_requires=[...])`` without running.

  ``setup.py`` is arbitrary code; executing third-party files during
  indexing would be an injection vector, so the AST is inspected
  statically and anything not literally visible is left unknown.
  """
  with open(path, encoding="utf-8") as handle:
    tree = ast.parse(handle.read(), filename=path)
  name, deps = None, []
  scripts, hints = _setup_py_facts(tree)
  for node in ast.walk(tree):
    if not isinstance(node, ast.Call):
      continue
    func = node.func
    called = getattr(func, "id", None) or getattr(func, "attr", None)
    if called != "setup":
      continue
    for keyword in node.keywords:
      if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
        name = keyword.value.value
      if keyword.arg == "install_requires" and isinstance(keyword.value,
                                                          (ast.List, ast.Tuple)):
        for element in keyword.value.elts:
          if isinstance(element, ast.Constant) and isinstance(element.value, str):
            deps.append(_normalize_pep508(element.value))
  return _ManifestFacts(project_name=name,
                        declared_dependencies=deps,
                        script_names=scripts,
                        import_hints=hints)


def _constant_str(node):
  if isinstance(node, ast.Constant) and isinstance(node.value, str):
    return node.value
  return None


def _setup_py_facts(tree):
  """Constant ``entry_points`` console scripts + ``packages`` hints.

  Only literal constants are trusted; anything dynamic stays unknown.
  """
  scripts = {}
  hints = []
  for node in ast.walk(tree):
    if not isinstance(node, ast.Call):
      continue
    func = node.func
    called = getattr(func, "id", None) or getattr(func, "attr", None)
    if called != "setup":
      continue
    for keyword in node.keywords:
      if keyword.arg == "packages" and isinstance(keyword.value, (ast.List, ast.Tuple)):
        for element in keyword.value.elts:
          declared = _constant_str(element)
          if declared:
            hints.append(declared.split(".")[0])
      if keyword.arg == "package_dir" and isinstance(keyword.value, ast.Dict):
        for key, value in zip(keyword.value.keys, keyword.value.values, strict=False):
          if _constant_str(key) == "":
            base = _constant_str(value)
            if base:
              hints.append(base)
      if keyword.arg == "entry_points" and isinstance(keyword.value, ast.Dict):
        for key, value in zip(keyword.value.keys, keyword.value.values, strict=False):
          if _constant_str(key) != "console_scripts":
            continue
          entries = []
          if isinstance(value, (ast.List, ast.Tuple)):
            entries = value.elts
          for element in entries:
            raw = _constant_str(element)
            if not raw or "=" not in raw:
              continue
            script_name, _, spec = raw.partition("=")
            script_name = script_name.strip()
            spec = spec.strip()
            if script_name and ":" in spec:
              scripts[script_name] = spec
  return scripts, hints


def _fetchcontent_repositories(text):
  """``{name: url}`` from `FetchContent_Declare` blocks, first wins.

  Each block is ``FetchContent_Declare(<name> ... GIT_REPOSITORY <url>
  ...)``; the URL token may be quoted or bare and the block may span
  lines. Only the stated URL is recorded — never invented — and a
  second declaration of the same name keeps the first stated URL, so
  the mapping stays deterministic in file order.
  """
  repositories = {}
  for match in re.finditer(
      r"\bFetchContent_Declare\s*\(\s*([A-Za-z0-9_.-]+)(.*?)\)",
      text,
      re.DOTALL,
  ):
    dep_name, body = match.group(1), match.group(2)
    if dep_name in repositories:
      continue
    url_match = re.search(r"\bGIT_REPOSITORY\s+(\"[^\"]+\"|\S+)", body)
    if url_match is None:
      continue
    url = url_match.group(1).strip().strip('"')
    if url:
      repositories[dep_name] = url
  return repositories


def _read_cmake(path):
  text = _read_text(path)
  name = None
  deps = []
  for match in re.finditer(r"\bproject\s*\(\s*([A-Za-z0-9_.-]+)", text):
    name = match.group(1)
    break
  for pattern in (r"\bfind_package\s*\(\s*([A-Za-z0-9_.-]+)",
                  r"\bFetchContent_Declare\s*\(\s*([A-Za-z0-9_.-]+)"):
    deps.extend(m.group(1) for m in re.finditer(pattern, text))
  return _ManifestFacts(project_name=name,
                        declared_dependencies=_dedup(deps),
                        declared_repositories=_fetchcontent_repositories(text),
                        cmake_targets=_cmake_targets(text))


def _cmake_targets(text):
  """Linkable CMake targets in wire form, namespaces only when stated.

  `add_library` names installed through an export set declared with
  an explicit `NAMESPACE` gain the ``<ns>::`` prefix; plain declared
  names stay bare. `ALIAS` targets resolve to their real target and
  are never claimed as separately linkable names.
  """
  aliases = {}
  for match in re.finditer(
      r"\badd_library\s*\(\s*([A-Za-z0-9_.-]+)\s+ALIAS\s+"
      r"([A-Za-z0-9_.-]+)", text):
    aliases[match.group(1)] = match.group(2)
  exports = {}
  for match in re.finditer(r"\binstall\s*\(\s*EXPORT\s+([A-Za-z0-9_.-]+)([^)]*)\)",
                           text, re.DOTALL):
    namespace = re.search(r"\bNAMESPACE\s+([A-Za-z0-9_.-]+)", match.group(2))
    exports[match.group(1)] = namespace.group(1) if namespace else None
  exported = {}
  for match in re.finditer(r"\binstall\s*\(\s*TARGETS\b([^)]*)\)", text, re.DOTALL):
    body = match.group(1)
    export_match = re.search(r"\bEXPORT\s+([A-Za-z0-9_.-]+)", body)
    names_part = body[:export_match.start()] if export_match else body
    for token in names_part.split():
      if token == "TARGETS":
        continue
      exported[token] = export_match.group(1) if export_match else None
  targets = []
  for match in re.finditer(r"\badd_library\s*\(\s*([A-Za-z0-9_.-]+)\b", text):
    name = match.group(1)
    real = aliases.get(name, name)
    wire = real
    if real in exported:
      namespace = exports.get(exported[real])
      if namespace:
        wire = f"{namespace}::{real}"
    if wire not in targets:
      targets.append(wire)
  return tuple(targets)


def _read_conanfile_txt(path):
  text = _read_text(path)
  section = re.search(r"\[requires\](.*?)(?:\n\[|\Z)", text, re.DOTALL)
  deps = []
  if section:
    for line in section.group(1).splitlines():
      token = line.strip().split("/")[0]
      if token:
        deps.append(token)
  return _ManifestFacts(declared_dependencies=_dedup(deps))


def _read_vcpkg_json(path):
  with open(path, encoding="utf-8") as handle:
    data = json.load(handle)
  deps = []
  for dep in data.get("dependencies") or []:
    if isinstance(dep, str):
      deps.append(dep)
    elif isinstance(dep, dict) and isinstance(dep.get("name"), str):
      deps.append(dep["name"])
  return _ManifestFacts(project_name=data.get("name"),
                        declared_dependencies=_dedup(deps))


def _read_unparsed(path):
  """Makefile / README: recorded for generation context, not parsed."""
  return _ManifestFacts()


def _read_text(path):
  with open(path, encoding="utf-8", errors="replace") as handle:
    return handle.read()


def _normalize_pep508(requirement):
  """``requests[socks]>=2 ; python_version>'3'`` -> ``requests``."""
  token = re.split(r"[;<>=!\[ \t]", requirement.strip(), maxsplit=1)[0]
  return token.strip()


def _dedup(items):
  return tuple(dict.fromkeys(items))


def _read_package_json(path):
  """Facts from ``package.json`` (the JS ecosystem manifest).

  ``project_name`` = the ``name`` field; ``declared_dependencies`` =
  the sorted union of ``dependencies`` + ``peerDependencies`` keys.
  ``devDependencies`` are deliberately EXCLUDED: they are tooling
  (eslint, jest, typescript), not runtime dependencies — matching the
  Python ``_read_pyproject`` precedent of runtime deps only, and
  keeping the deps-first indexing lane from chasing build tooling.
  Range specifiers are stripped (``^4.17.21`` → ``lodash``); scoped
  names are kept whole (``@babel/core``).
  """
  with open(path, "rb") as handle:
    data = json.loads(handle.read().decode("utf-8", errors="replace"))
  if not isinstance(data, dict):
    return _ManifestFacts()
  deps = []
  for section in ("dependencies", "peerDependencies"):
    entries = data.get(section) or {}
    if isinstance(entries, dict):
      deps.extend(
          _strip_npm_range(key) for key in entries if isinstance(key, str) and key)
  name = data.get("name")
  scripts_raw = data.get("scripts") or {}
  scripts = {}
  if isinstance(scripts_raw, dict):
    scripts = {
        key: value
        for key, value in scripts_raw.items()
        if isinstance(key, str) and isinstance(value, str) and value
    }
  return _ManifestFacts(project_name=name if isinstance(name, str) else None,
                        declared_dependencies=deps,
                        script_names=scripts)


def _read_cargo_toml(path):
  """Facts from ``Cargo.toml`` (the Rust ecosystem manifest).

  ``project_name`` = the ``[package] name`` (the crate name — what
  ``use <crate>::...`` spellings from dependents resolve against).
  ``declared_dependencies`` = sorted keys across ``[dependencies]`` and
  ``[target.<cfg>.dependencies]``; ``dev-dependencies`` and
  ``build-dependencies`` are deliberately EXCLUDED (tooling/build
  inputs, not runtime links — same precedent as the npm reader's
  devDependencies exclusion). Renamed deps keep the LOCAL name
  (``foo = { package = "bar" }`` → ``foo``): that is the spelling
  ``use`` paths write.
  """
  import tomllib

  try:
    with open(path, "rb") as handle:
      data = tomllib.load(handle)
  except tomllib.TOMLDecodeError as error:
    raise ValueError(f"Invalid TOML in {path}") from error
  if not isinstance(data, dict):
    return _ManifestFacts()
  package = data.get("package") or {}
  name = package.get("name") if isinstance(package, dict) else None
  deps = []
  dependencies = data.get("dependencies") or {}
  if isinstance(dependencies, dict):
    deps.extend(key for key in dependencies if isinstance(key, str) and key)
  target = data.get("target") or {}
  if isinstance(target, dict):
    for target_value in target.values():
      if not isinstance(target_value, dict):
        continue
      section = target_value.get("dependencies") or {}
      if isinstance(section, dict):
        deps.extend(key for key in section if isinstance(key, str) and key)
  return _ManifestFacts(
      project_name=name if isinstance(name, str) and name else None,
      declared_dependencies=sorted(deps),
  )


def _read_go_mod(path):
  """Facts from ``go.mod`` (the Go ecosystem manifest).

  ``project_name`` = the module path's last element (what the lane key
  and dependent import spellings surface). ``declared_dependencies`` =
  sorted module paths across single-line and block ``require`` entries;
  ``replace``/``exclude``/``retract`` are deliberately ignored (source
  and version-selection facts, not additional import paths — same
  precedent as ignoring renamed Rust deps). Malformed input yields
  empty facts, never raises: a broken go.mod must not fail a load.
  """
  with open(path, encoding="utf-8") as handle:
    text = handle.read()
  module = None
  deps = []
  in_block = False
  for raw_line in text.splitlines():
    index = raw_line.find("//")
    line = (raw_line if index < 0 else raw_line[:index]).strip()
    if not line:
      continue
    if in_block:
      if line == ")":
        in_block = False
      else:
        parts = line.split()
        if len(parts) >= 2 and parts[0] != ")":
          deps.append(parts[0])
      continue
    if line.startswith("require"):
      body = line[len("require"):].strip()
      if body.startswith("("):
        in_block = True
      else:
        parts = body.split()
        if len(parts) >= 2:
          deps.append(parts[0])
      continue
    if line.startswith("module") and module is None:
      parts = line[len("module"):].split()
      if parts:
        module = parts[0]
  project_name = module.rsplit("/", 1)[-1] if module else None
  return _ManifestFacts(project_name=project_name,
                        declared_dependencies=sorted(set(deps)))


def _strip_npm_range(spec):
  """Drop an npm range specifier, keeping the package name.

  Range pieces (``^ ~ > < <= >= = * x``) are separators; everything
  from the first one on is the version range. Scoped names contain
  ``/`` but no range pieces, so ``@babel/core`` passes through whole.
  """
  for index, char in enumerate(spec):
    if char in "^~><=*x":
      return spec[:index].strip()
  return spec.strip()


_MANIFEST_READERS = {
    "pyproject": _read_pyproject,
    "setup_py": _read_setup_py,
    "cmake": _read_cmake,
    "conanfile": _read_conanfile_txt,
    "vcpkg": _read_vcpkg_json,
    "package_json": _read_package_json,
    "cargo_toml": _read_cargo_toml,
    "go_mod": _read_go_mod,
    "makefile": _read_unparsed,
    "readme": _read_unparsed,
}


def _derive_package_facts(package_root, manifests, languages):
  """Deterministic package facts for the PackageRecord, by language."""
  facts = {
      "import_roots": (),
      "import_origin": "unknown",
      "cmake_targets": (),
      "cmake_origin": "unknown",
      "script_names": {},
  }
  scripts = {}
  for manifest in manifests:
    scripts.update(manifest.script_names)
    if manifest.cmake_targets and not facts["cmake_targets"]:
      facts["cmake_targets"] = tuple(manifest.cmake_targets)
      facts["cmake_origin"] = "manifest"
  if scripts:
    facts["script_names"] = scripts
  # Import roots are NOT derived here: root detection is the owning
  # language adapter's job (it alone knows the language's import
  # semantics — manifests, self-import evidence, layout). The parse
  # stage constructs path-bound adapters and publishes each one's
  # detected roots/origin onto the package record before any
  # persistence, so the loader stays language-agnostic: it loads
  # files and manifests, it does not interpret roots.
  return facts


def _detect_languages(package_root, manifests):
  """All participating languages: decisive manifests, else census.

  Every language whose ``MANIFEST_KINDS`` intersect the scanned
  manifest kinds is included, in the adapters' registration order
  (Python before C++), so the first element is the primary language.
  A tree with no matched manifest falls back to the file-extension
  census, which keeps every language with a non-zero count: per-file
  parsing is extension-dispatched anyway, so detection describes
  reality instead of crowning a winner.
  """
  manifest_kinds = _manifest_kinds_by_language()
  kinds = {manifest.kind for manifest in manifests}
  matched = tuple(language for language, kinds_of_language in manifest_kinds.items()
                  if kinds & set(kinds_of_language))
  if matched:
    return matched
  # File-extension census fallback: one vote per source file, the
  # adapter's own extension list is the single source of truth. The
  # iteration order is the manifest-kinds map's (Python before C++,
  # which is registration order -- see `parsing.language_registry`), so
  # `present[0]` stays the primary.
  census = {language: 0 for language in manifest_kinds}
  extensions_by_language = {
      adapter_for_language(language).EXTENSIONS: language for language in manifest_kinds
  }
  gitignore = gitignore_dirs(package_root)
  for _current, dirs, files in os.walk(package_root):
    dirs[:] = [d for d in dirs if not is_ignored_dir(d, gitignore)]
    for filename in files:
      for extensions, language in extensions_by_language.items():
        if filename.endswith(extensions):
          census[language] += 1
  present = tuple(language for language in manifest_kinds if census[language] > 0)
  if present:
    return present
  raise SourceLoadError(
      f"Cannot determine the language of {package_root!r}: no Python, "
      "C++, Rust, or Go manifests and no .py/.cpp/.hpp/.rs/.go sources")
