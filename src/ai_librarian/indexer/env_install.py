"""Environment installer: provision named providers into an env folder.

Part B (see ``docs/MORE_FIXES.md``): when a package needs a dependency
that no local source provides, the indexer can fetch the provider into
a user-chosen *environment root* instead of failing — but only with
tempered, templated commands. This module is the only place that
touches the network/subprocess for acquisition, and it executes
**nothing but fixed argv templates**: the provider name/URL are
validated identifiers/URLs interpolated into argv lists, never shell
strings. No upstream build scripts run (phase 1: `git clone`,
`apt-get download` + `dpkg-deb -x`, `dnf download` + `rpm2cpio|cpio`,
`pip download` + wheel unzip).

Layout under the root:

    <root>/src/<name>        git/wheel providers (indexable source)
    <root>/apt-root/         deb extractions (usr/include, usr/lib)
    <root>/rpm-root/         rpm extractions
    <root>/deb-pkgs/         deb download staging (removed after extract)
    <root>/rpm-pkgs/         dnf download staging
    <root>/wheels/           pip download staging
    <root>/.env-manifest.json  present-providers record (skip-if-present)

Policy gates execution, never suitability decisions happen here:
`never` never invokes the runner; `manual` installs only
operator-named providers (the caller decides); `auto` allows
deterministic discovery proposals (stages 1-2) to install. Every
failure (invalid provider, missing tool, nonzero exit) degrades to
``None`` with a warning — acquisition must never abort a run that
would otherwise proceed.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import time
import zipfile

_LOG = logging.getLogger(__name__)

#: Closed provider methods. Anything outside this enum is rejected
#: before any argv is built (never execute shell text from anywhere).
#: `cmake` is the build-based exception: it runs upstream CMake code,
#: so it is additionally gated by the build policy (see `ensure`).
ENV_METHODS = ("git", "deb", "rpm", "wheel", "cmake")

#: Methods that execute upstream build code. Gated by the build policy
#: on top of the install policy; never enabled by `install_policy` alone.
BUILD_METHODS = frozenset(("cmake",))

#: Provider identifiers: bare names only, no path separators, no
#: leading dot/dash (argv-injection guard for `git clone <name-flags>`).
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")

#: How long one installer command may run before it is killed.
_INSTALL_TIMEOUT_S = 600


def _default_runner(argv, cwd=None):
  """Real subprocess runner: argv list, `shell=False`, captured output.

  Returns ``(returncode, stdout, stderr)``; timeouts collapse to a
  failing returncode so callers degrade uniformly.
  """
  try:
    proc = subprocess.run(argv,
                          cwd=cwd,
                          shell=False,
                          capture_output=True,
                          text=True,
                          timeout=_INSTALL_TIMEOUT_S)
  except (OSError, subprocess.SubprocessError) as error:
    return 127, "", str(error)
  return proc.returncode, proc.stdout, proc.stderr


def is_valid_provider_name(name):
  """True when `name` is a bare identifier safe for path/argv use."""
  return bool(_NAME_RE.match(name or ""))


def env_include_dirs(root):
  """Existing header directories provisioned under an environment root.

  Layout candidates (``docs/MORE_FIXES.md`` B.4.2): the extracted
  system trees (``apt-root/usr/include``, ``rpm-root/usr/include``)
  and, for each provider checkout under ``src/``, both the checkout
  root (``src/<name>``, e.g. ``src/dcpl`` → ``<dcpl/threadpool.h>``)
  and its ``include/`` subdirectory when present (e.g.
  ``src/pybind11`` → ``<pybind11/...>``). Providers installed by the
  build method add ``cmake/<name>/include``. Returns a sorted,
  de-duplicated tuple of absolute paths; empty when `root` is unset
  or absent. Read-only: installing stays the caller's decision.
  """
  if not root:
    return ()
  root = os.path.abspath(os.path.expanduser(root))
  candidates = [
      os.path.join(root, "apt-root", "usr", "include"),
      os.path.join(root, "rpm-root", "usr", "include"),
  ]
  src = os.path.join(root, "src")
  if os.path.isdir(src):
    for entry in sorted(os.listdir(src)):
      child = os.path.join(src, entry)
      if not os.path.isdir(child):
        continue
      candidates.append(child)
      candidates.append(os.path.join(child, "include"))
  cmake_root = os.path.join(root, "cmake")
  if os.path.isdir(cmake_root):
    for entry in sorted(os.listdir(cmake_root)):
      child = os.path.join(cmake_root, entry)
      if os.path.isdir(child):
        candidates.append(os.path.join(child, "include"))
  found = []
  seen = set()
  for candidate in candidates:
    resolved = os.path.realpath(candidate)
    if resolved in seen or not os.path.isdir(resolved):
      continue
    seen.add(resolved)
    found.append(resolved)
  return tuple(sorted(found))


class EnvInstaller:
  """Provision named providers into one environment root.

  The runner is injectable (constructor arg) so tests observe exact
  argv without touching the network — the same seam style as the
  store/gateway injection elsewhere in the indexer. `which` is
  injectable for the same reason (tool-presence probes).
  """

  def __init__(self,
               root,
               policy="never",
               build_policy="never",
               runner=None,
               which=None):
    """Create an installer for `root` under `policy`.

    Args:
      root: absolute environment root (empty = disabled; `ensure`
        always returns None).
      policy: "never" | "manual" | "auto" (validated upstream by
        config materialization; anything else degrades to never).
      build_policy: "never" | "manual" | "auto" governing the
        build-based methods (see `BUILD_METHODS`): a second opt-in
        on top of `policy`, because builds execute upstream code.
        Anything else degrades to never.
      runner: callable ``(argv, cwd=None) -> (rc, stdout, stderr)``;
        defaults to the real subprocess runner.
      which: callable ``(name) -> path|None``; defaults to
        `shutil.which`.
    """
    self._root = os.path.abspath(os.path.expanduser(root)) if root else ""
    self._policy = policy if policy in ("never", "manual", "auto") else "never"
    self._build_policy = (build_policy if build_policy in ("never", "manual",
                                                           "auto") else "never")
    self._runner = runner if runner is not None else _default_runner
    self._which = which if which is not None else shutil.which

  @property
  def root(self):
    """The absolute environment root ("" when disabled)."""
    return self._root

  @property
  def src_dir(self):
    """``<root>/src`` — where indexable provider source lives."""
    return os.path.join(self._root, "src") if self._root else ""

  def present_entry(self, name):
    """Manifest entry for `name`, or None when not recorded present."""
    if not is_valid_provider_name(name):
      return None
    return self._load_manifest().get(name)

  def ensure(self, provider):
    """Install `provider` unless already present; entry dict or None.

    `provider` is a plain dict: ``{"method": ..., "name": ...,
    "url": ... (git/cmake only)}``. Under policy "never", or when the
    root is disabled, this always returns None without invoking the
    runner. Build methods additionally require the build policy to
    permit them (see `_build_allowed`). Invalid providers (bad
    identifier, unknown method, disallowed git host) are rejected
    before any argv is built.
    """
    if not self._root or self._policy == "never":
      return None
    if not isinstance(provider, dict):
      return None
    method = provider.get("method")
    name = provider.get("name")
    url = provider.get("url")
    if method not in ENV_METHODS or not is_valid_provider_name(name):
      _LOG.warning("Environment installer: rejecting invalid provider %r", provider)
      return None
    if method in BUILD_METHODS and not self._build_allowed(name):
      _LOG.info(
          "Environment installer: build method %r for %r not permitted "
          "(build_policy=%s)", method, name, self._build_policy)
      return None
    existing = self._load_manifest().get(name)
    if existing is not None and existing.get("method") == method:
      return existing
    if method == "git":
      if not url or not _url_allowed(url):
        _LOG.warning("Environment installer: rejecting git provider %r (bad URL)",
                     provider)
        return None
      entry = self._install_git(name, url)
    elif method == "cmake":
      if not url or not _url_allowed(url):
        _LOG.warning("Environment installer: rejecting cmake provider %r (bad URL)",
                     provider)
        return None
      entry = self._install_cmake(name, url)
    elif method == "deb":
      entry = self._install_deb(name)
    elif method == "rpm":
      entry = self._install_rpm(name)
    else:
      entry = self._install_wheel(name)
    if entry is not None:
      self._record(entry)
    return entry

  def _build_allowed(self, name):
    """True when the build policy permits a build-method install.

    The install policy gates *whether* anything installs; the build
    policy gates the methods that execute upstream code. "auto"
    permits unconditionally; "manual" permits only operator-named
    providers (recorded in the manifest at install time under the
    "manual" install path — see `_record` callers); "never" permits
    nothing. Kept deliberately strict: an unknown name never builds.
    """
    if self._build_policy == "auto":
      return True
    if self._build_policy == "manual":
      return name in self._load_manifest()
    return False

  def _clone_git_tree(self, name, url):
    """Clone `url` into ``src/<name>`` unless present; clone argv or None."""
    dest = os.path.join(self.src_dir, name)
    if os.path.isdir(dest):
      return []
    argv = ["git", "clone", "--depth", "1", "--", url, dest]
    if not self._run(argv):
      return None
    return argv

  def _install_git(self, name, url):
    dest = os.path.join(self.src_dir, name)
    argv = self._clone_git_tree(name, url)
    if argv is None:
      return None
    return self._entry(name, "git", url, dest, ref=None, argv=argv)

  def _install_cmake(self, name, url):
    # Build-based method: clone the provider tree, then configure +
    # install it (fixed argv templates) into `cmake/<name>` under the
    # env root. Executes upstream CMake code — hence the separate
    # build opt-in in `ensure` — and degrades to None on any failure.
    if not self._tool("cmake"):
      _LOG.warning("Environment installer: cmake provider %r needs cmake on PATH", name)
      return None
    clone_argv = self._clone_git_tree(name, url)
    if clone_argv is None:
      return None
    src = os.path.join(self.src_dir, name)
    if not os.path.isfile(os.path.join(src, "CMakeLists.txt")):
      _LOG.warning(
          "Environment installer: cmake provider %r has no CMakeLists.txt at %s", name,
          src)
      return None
    prefix = os.path.join(self._root, "cmake", name)
    build_dir = os.path.join(self._root, "cmake-build", name)
    os.makedirs(build_dir, exist_ok=True)
    cmake_root = os.path.join(self._root, "cmake")
    prefix_entries = []
    if os.path.isdir(cmake_root):
      prefix_entries = [
          os.path.join(cmake_root, entry)
          for entry in sorted(os.listdir(cmake_root))
          if os.path.isdir(os.path.join(cmake_root, entry))
      ]
    configure_argv = [
        "cmake",
        "-S",
        src,
        "-B",
        build_dir,
        f"-DCMAKE_INSTALL_PREFIX={prefix}",
        "-DCMAKE_BUILD_TYPE=Release",
        "-DBUILD_SHARED_LIBS=OFF",
    ]
    if prefix_entries:
      configure_argv.append("-DCMAKE_PREFIX_PATH=" + ";".join(prefix_entries))
    rc, _out, _err = self._call(configure_argv)
    if rc != 0:
      _LOG.warning("Environment installer: cmake configure %s failed", name)
      return None
    build_argv = ["cmake", "--build", build_dir, "--target", "install"]
    if not self._run(build_argv):
      return None
    return self._entry(name,
                       "cmake",
                       url,
                       prefix,
                       ref=None,
                       argv=configure_argv + build_argv)

  def _install_deb(self, name):
    # Existence check first: `apt-cache show` must know the package.
    if not self._tool("apt-cache") or not self._tool("apt-get") or not self._tool(
        "dpkg-deb"):
      return None
    rc, _out, _err = self._call(["apt-cache", "show", name])
    if rc != 0:
      _LOG.warning("Environment installer: apt-cache show %s failed", name)
      return None
    # Dependency closure (libraries only, no recommends): the -dev
    # package carries the headers, its library deps carry the rest.
    closure = self._deb_closure(name)
    if closure is None:
      return None
    dest_root = os.path.join(self._root, "apt-root")
    staging = os.path.join(self._root, "deb-pkgs")
    os.makedirs(dest_root, exist_ok=True)
    os.makedirs(staging, exist_ok=True)
    download_argv = ["apt-get", "download"] + closure
    rc, _out, _err = self._call(download_argv, cwd=staging)
    if rc != 0:
      _LOG.warning("Environment installer: apt-get download %s failed", name)
      return None
    debs = sorted(f for f in os.listdir(staging) if f.endswith(".deb"))
    if not debs:
      _LOG.warning("Environment installer: apt-get download %s produced no .deb", name)
      return None
    argv = list(download_argv)
    for deb in debs:
      extract_argv = ["dpkg-deb", "-x", deb, dest_root]
      if not self._run(extract_argv, cwd=staging):
        return None
      argv += extract_argv
    return self._entry(name, "deb", None, dest_root, ref=",".join(closure), argv=argv)

  def _deb_closure(self, name):
    """Library dependency closure of `name` via apt-cache, or None.

    `apt-cache depends --recurse --no-recommends` lines are package
    names (plus metadata like ``<virtual>``/``|`` alternatives, kept
    only when they are valid identifiers that resolve). The named
    package itself leads the closure.
    """
    rc, out, _err = self._call(
        ["apt-cache", "depends", "--recurse", "--no-recommends", name])
    if rc != 0:
      _LOG.warning("Environment installer: apt-cache depends %s failed", name)
      return None
    closure = [name]
    for line in out.splitlines():
      # Real format: dep lines are "  Depends: <pkg>" (also
      # PreDepends/Recommends/Suggests); the header line is the
      # queried package itself; "|Depends:" marks an alternative
      # (skipped — the first alternative line already named a real
      # package) and "<virtual>" tokens are dropped as unresolvable.
      text = line.strip()
      if ":" in text:
        text = text.split(":", 1)[1].strip()
      if (not text or text.startswith("|") or text.startswith("<") or " " in text or
          "\t" in text):
        continue
      if is_valid_provider_name(text) and text not in closure:
        closure.append(text)
    return closure

  def _install_rpm(self, name):
    if not self._tool("dnf") or not self._tool("rpm2cpio") or not self._tool("cpio"):
      return None
    dest_root = os.path.join(self._root, "rpm-root")
    staging = os.path.join(self._root, "rpm-pkgs")
    os.makedirs(dest_root, exist_ok=True)
    os.makedirs(staging, exist_ok=True)
    download_argv = ["dnf", "download", "--resolve", f"--downloaddir={staging}", name]
    rc, _out, _err = self._call(download_argv)
    if rc != 0:
      _LOG.warning("Environment installer: dnf download %s failed", name)
      return None
    rpms = sorted(f for f in os.listdir(staging) if f.endswith(".rpm"))
    if not rpms:
      _LOG.warning("Environment installer: dnf download %s produced no .rpm", name)
      return None
    # Every downloaded rpm (the closure) extracts; `rpm2cpio` stdout
    # (the cpio archive bytes) is spooled to a file, then `cpio`
    # extracts it — two argv steps, never a shell pipeline.
    argv = list(download_argv)
    for rpm in rpms:
      cpio_path = os.path.join(dest_root, f".{rpm}.cpio")
      if not self._spool_rpm2cpio(os.path.join(staging, rpm), cpio_path, cwd=dest_root):
        return None
      extract_argv = ["cpio", "-idmv"]
      rc, _out, _err = self._call(extract_argv, cwd=dest_root)
      if rc != 0:
        _LOG.warning("Environment installer: cpio extract %s failed", rpm)
        return None
      argv += ["rpm2cpio", rpm] + extract_argv
      try:
        os.unlink(cpio_path)
      except OSError:
        pass
    return self._entry(name, "rpm", None, dest_root, ref=",".join(rpms), argv=argv)

  def _install_wheel(self, name):
    if not self._tool("python3") and not self._tool("pip") and not self._tool("pip3"):
      return None
    dest = os.path.join(self.src_dir, name)
    staging = os.path.join(self._root, "wheels")
    # `dest` is created only at extraction time (below): a failed
    # download must never leave an empty package root in the ladder.
    os.makedirs(staging, exist_ok=True)
    pip = self._tool("pip3") or self._tool("pip") or "pip3"
    # --no-deps: the env records exactly the provider named, never a
    # transitive install tree. The wheel stages under wheels/ and
    # unzips into src/<name>, so src/ stays pure indexable source.
    download_argv = [pip, "download", "--no-deps", "--dest", staging, name]
    rc, _out, _err = self._call(download_argv)
    if rc != 0:
      _LOG.warning("Environment installer: pip download %s failed", name)
      return None
    wheels = [f for f in sorted(os.listdir(staging)) if f.endswith(".whl")]
    if not wheels:
      _LOG.warning("Environment installer: pip download %s produced no wheel", name)
      return None
    wheel_path = os.path.join(staging, wheels[0])
    try:
      os.makedirs(dest, exist_ok=True)
      with zipfile.ZipFile(wheel_path) as archive:
        archive.extractall(dest)
    except (OSError, zipfile.BadZipFile) as error:
      _LOG.warning("Environment installer: wheel unzip %s failed: %s", name, error)
      return None
    try:
      os.unlink(wheel_path)
    except OSError:
      pass
    return self._entry(name, "wheel", None, dest, ref=wheels[0], argv=download_argv)

  def _spool_rpm2cpio(self, rpm_path, cpio_path, cwd=None):
    """Run `rpm2cpio <rpm>` spooling its stdout bytes to `cpio_path`.

    The cpio archive is binary, so this does not use the text runner:
    the default path streams stdout to the spool file directly. An
    injected runner may instead write the spool itself; when it does
    not, this degrades to False (nothing extracted).
    """
    if self._runner is not _default_runner:
      rc, _out, _err = self._call(["rpm2cpio", rpm_path], cwd=cwd)
      if rc != 0:
        _LOG.warning("Environment installer: rpm2cpio %s failed", rpm_path)
        return False
      return os.path.isfile(cpio_path)
    try:
      with open(cpio_path, "wb") as spool:
        proc = subprocess.run(["rpm2cpio", rpm_path],
                              cwd=cwd,
                              shell=False,
                              stdout=spool,
                              stderr=subprocess.PIPE,
                              timeout=_INSTALL_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as error:
      _LOG.warning("Environment installer: rpm2cpio %s raised %s", rpm_path, error)
      return False
    if proc.returncode != 0:
      _LOG.warning("Environment installer: rpm2cpio %s exited %s", rpm_path,
                   proc.returncode)
      return False
    return True

  def _tool(self, name):
    """Resolved path for `name`, or None (missing tools degrade)."""
    try:
      return self._which(name)
    except Exception:  # a broken which must never abort a run
      return None

  def _call(self, argv, cwd=None):
    try:
      return self._runner(argv, cwd=cwd)
    except Exception as error:  # runner bugs degrade, never abort
      _LOG.warning("Environment installer: %s raised %s", argv[0] if argv else "?",
                   error)
      return 127, "", str(error)

  def _run(self, argv, cwd=None):
    rc, _out, _err = self._call(argv, cwd=cwd)
    if rc != 0:
      _LOG.warning("Environment installer: %s exited %s", " ".join(argv[:3]), rc)
      return False
    return True

  def _entry(self, name, method, url, path, ref, argv):
    return {
        "name": name,
        "method": method,
        "url": url,
        "ref": ref,
        "path": path,
        "argv": list(argv),
        "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

  def _manifest_path(self):
    return os.path.join(self._root, ".env-manifest.json")

  def _load_manifest(self):
    try:
      with open(self._manifest_path(), encoding="utf-8") as handle:
        data = json.load(handle)
    except (OSError, ValueError, TypeError):
      return {}
    providers = data.get("providers") if isinstance(data, dict) else None
    return providers if isinstance(providers, dict) else {}

  def _record(self, entry):
    providers = self._load_manifest()
    providers[entry["name"]] = entry
    path = self._manifest_path()
    os.makedirs(self._root, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
      json.dump({"providers": providers}, handle, indent=2, sort_keys=True)
      handle.write("\n")
    os.replace(tmp, path)


_URL_FORBIDDEN = set(" \t\r\n;|&$`\"'<>\\(){}[]!*?~#")


def _url_allowed(url):
  """Git URLs only: https/ssh/git@ forms with a host; never file:.

  Whitespace and shell metacharacters are rejected outright even
  though argv execution is `shell=False` — a URL carrying them is
  never a legitimate clone source, and rejecting keeps the argv
  template honest for the manifest record.
  """
  if not isinstance(url, str) or not url:
    return False
  if any(ch in _URL_FORBIDDEN for ch in url):
    return False
  if url.startswith("file:"):
    return False
  if url.startswith("git@"):
    return "@" in url and ":" in url
  lowered = url.lower()
  return (lowered.startswith("https://") or lowered.startswith("ssh://") or
          lowered.startswith("git://"))


def _first_line(text):
  for line in (text or "").splitlines():
    line = line.strip()
    if line:
      return line
  return None
