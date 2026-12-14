"""`compile_commands.json` as the default C++ flag source.

The parent-side resolver for real compilation flags. Precedence:
an explicit configured path, then a
discovered DB next to the package (clangd-style), then generation via
the project's own configure tool, else ``None`` — the heuristic
wrapper flags of `clang_session.py` stay the fallback and every
failure mode below is soft.

This module runs in the *parent* only: the spawned libclang child
never invokes cmake/meson, it consumes the resolved flag_groups
passed over the pipe.

Data flow:

  package_root + compile_commands mode ("auto"/"off"/path)
  -> resolve_flag_source():
      1. explicit path -> read DB -> flag_groups (or explicit_miss)
      2. mode == "auto" -> discover DB next to package -> flag_groups
                             (or discovery_miss)
      3. mode == "auto" -> generate via project's configure tool
                           (cmake -B build, meson setup, etc.)
                           -> flag_groups (or generation_miss)
      4. mode == "off" or all above fail -> None (heuristic flags)
  -> build_flag_groups(entries, package_root, on_degradation=...)
      -> group compile commands by target, deduplicate flags
  -> cached in IndexPipeline._flag_groups for the package

Why every failure mode is soft:

  * Explicit path missing -> explicit_miss, but "auto" mode continues
    to discovery/generation — a bad explicit path doesn't kill the run.
  * Discovery misses (no DB next to package) -> expected in "auto";
    generation runs next.
  * Generation fails (configure crashes, no toolchain) -> heuristic
    wrapper flags stay in charge, exactly as before this feature.
  * Only when ALL stages fail does the package get heuristic flags —
    and that's logged as a degradation event, not a run failure.

The degrade reason/detail is appended to compile_db_fallbacks (surfaced
via run stats) and warned at point of occurrence, so the run log says
*why* a package got heuristic flags without flipping the exit code.

Why parent-only: libclang children are isolated processes that can't
safely invoke cmake/meson or read arbitrary files. The parent resolves
flags once per package, caches them, and passes flag_groups down to
each file's parse request over the pipe.
data on `ParseRequest.flag_groups`. It must stay dependency-free
(stdlib only, no `clang` import) and importable without libclang.
"""

import hashlib
import json
import logging
import os
import shlex
import shutil
import subprocess

from ai_librarian.parsing.cpp import make_db as _make_db

_LOG = logging.getLogger(__name__)

#: Where generated DBs park when no committed one was found (Q1
#: decision: inside the package root, so the next run *discovers* it
#: and generation acts as its own run-to-run cache). The scratch
#: configure directory lives under the same name plus a suffix and is
#: always removed; `source_loader._IGNORED_DIRS` carries the name too
#: so a crashed run's leftovers never enter the index.
SCRATCH_DIR_NAME = ".compile-db-scratch"

#: Generated/committed DB file name, relative to a package root.
DB_FILE_NAME = "compile_commands.json"

#: Wall-clock budget for one cmake/meson configure run (Q2 decision).
DEFAULT_GENERATE_TIMEOUT_S = 180

#: Safety cap on distinct flag-groups per package (Q2 decision): at
#: the cap, the tail merges into the largest group (logged).
DEFAULT_MAX_GROUPS = 600

#: Cap on captured configure-tool stderr, so a chatty broken project
#: cannot balloon the parent's memory.
MAX_OUTPUT_BYTES = 1 << 20

#: Marker for the make sentinels: not an argv template but a dispatch
#: key consumed by `generate_compile_db` (the make generator has no
#: configure command — it runs make's dry run in the package root).
_MAKE_GENERATOR = object()

#: Build-definition files that trigger which configure generator, in
#: preference order. Both present → cmake (more complete databases).
#: The bazel row runs `bazel-compile-commands` (kiron1's converter —
#: "CMAKE_EXPORT_COMPILE_COMMANDS for Bazel"), NOT bazel directly:
#: bazel has no native exporter, and the converter wraps the fragile
#: parts (aquery jsonproto parsing, tree artifacts, execroot symlink
#: resolution) and writes the same artifact into the scratch dir. It
#: shells out to a `bazel` binary itself, so a workspace without one
#: (or without the converter) soft-falls back, same as any other
#: missing tool.
_GENERATORS = (
    # (sentinel file, argv template for a configure-only, out-of-source
    #  run that writes compile_commands.json into the scratch dir)
    ("CMakeLists.txt", ("cmake", "-S", ".", "-B", SCRATCH_DIR_NAME,
                        "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON")),
    ("meson.build", ("meson", "setup", SCRATCH_DIR_NAME)),
    ("MODULE.bazel", ("bazel-compile-commands", "-o",
                      f"{SCRATCH_DIR_NAME}/{DB_FILE_NAME}")),
    ("WORKSPACE", ("bazel-compile-commands", "-o",
                   f"{SCRATCH_DIR_NAME}/{DB_FILE_NAME}")),
    ("WORKSPACE.bazel", ("bazel-compile-commands", "-o",
                         f"{SCRATCH_DIR_NAME}/{DB_FILE_NAME}")),
    # Makefile projects dispatch to the make dry-run generator
    # (make_db.generate_make_db): `make -Bnkw -j1 --print-directory`
    # expands every recipe without executing one, and the parser
    # lowers the stream into DB entries. Same failure contract as the
    # configure generators — all soft, `generate-failed` on failure.
    ("Makefile", _MAKE_GENERATOR),
    ("makefile", _MAKE_GENERATOR),
    ("GNUmakefile", _MAKE_GENERATOR),
)

#: Files whose content feeds `fingerprint_build_defs`.
_FINGERPRINT_SUFFIXES = (".cmake", ".bzl")
_FINGERPRINT_NAMES = frozenset([
    "CMakeLists.txt",
    "meson.build",
    "meson_options.txt",
    "Makefile",
    "makefile",
    "GNUmakefile",
    "MODULE.bazel",
    "WORKSPACE",
    "WORKSPACE.bazel",
    "BUILD",
    "BUILD.bazel",
])

#: Semantic flags kept verbatim, glued (`-Iinc`) or separated (`-I inc`).
#: `-isystem`/`-iquote`/`-include` are kept glued too (their separated
#: form is handled by `_KEEP_TAKING`).
_KEEP_PREFIXES = ("-D", "-U", "-I", "-std", "-isystem", "-iquote", "-include", "-fno-",
                  "-m", "-stdlib")
_KEEP_EXACT = frozenset(["-nostdinc", "-nostdinc++"])
#: Semantic flags that consume the *next* argument (the separated form
#: of the keep prefixes, plus the path-taking selectors).
_KEEP_TAKING = frozenset([
    "-D",
    "-U",
    "-I",
    "-std",
    "-stdlib",
    "-isystem",
    "-iquote",
    "-include",
    "-target",
    "-isysroot",
    "--sysroot",
])
#: Build-only flags dropped; the `-MF/-MT/-MJ` trio also consumes the
#: following dependency-file name.
_DROP_EXACT = frozenset([
    "-c",
    "-shared",
    "-static",
    "-MF",
    "-MT",
    "-MJ",
    "-MMD",
    "-MP",
    "-MM",
])
#: GCC-only selectors that arrive via the generic `-fno-` keep-prefix
#: but that clang rejects outright (Bazel toolchains emit them
#: unconditionally). Matched *after* prefix rules — `-fno-` is otherwise
#: a legitimate semantic keep (`-fno-exceptions` etc.), so a prefix
#: blacklist would over-drop.
_DROP_EXACT_GCC_ONLY = frozenset(["-fno-canonical-system-headers"])

#: Flags whose following/glued value is a filesystem path relative to
#: the DB entry's build `directory` (`_anchor_flags`).
_PATH_TAKING = frozenset(["-I", "-isystem", "-iquote", "-include"])
_GLUED_PATH_PREFIXES = ("-I", "-isystem", "-iquote")
_DROP_PREFIXES = ("-o", "-g", "-O", "-Werror", "-fsanitize", "-Wl,", "-l", "-L")
#: Input (and stray output) file names, by extension. Case matters for
#: `.C`, so the raw name is matched against the tuple directly.
_SOURCE_SUFFIXES = (
    ".cpp",
    ".cc",
    ".cxx",
    ".c++",
    ".c",
    ".C",
    ".m",
    ".mm",
    ".h",
    ".hpp",
    ".hh",
    ".hxx",
    ".inc",
    ".ipp",
    ".inl",
    ".ixx",
    ".cppm",
    ".mpp",
)


def fingerprint_build_defs(package_root):
  """Content+mtime hash of the build-definition tree; ``None`` if none.

  Walks the package for `CMakeLists.txt` / `meson.build` /
  `meson_options.txt` / makefiles / `*.cmake` and folds
  (relative path, mtime, content) into one digest. Stable across
  unchanged re-runs, different when the build definition changed — the
  regeneration gate for the generated-DB cache.
  """
  root = os.path.realpath(package_root)
  parts = []
  for current, dirs, files in os.walk(root):
    dirs[:] = sorted(d for d in dirs if not d.startswith("."))
    for name in sorted(files):
      if name not in _FINGERPRINT_NAMES and not name.endswith(_FINGERPRINT_SUFFIXES):
        continue
      path = os.path.join(current, name)
      rel = os.path.relpath(path, root).replace(os.sep, "/")
      try:
        stat = os.stat(path)
        with open(path, encoding="utf-8", errors="replace") as handle:
          content = handle.read()
      except OSError:
        continue
      parts.append(f"{rel}|{stat.st_mtime_ns}|{content}")
  if not parts:
    return None
  return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _generator_command(package_root):
  """First matching configure argv for the package, or ``None``.

  Returns the `_MAKE_GENERATOR` marker when a make sentinel matches —
  `generate_compile_db` dispatches that to `make_db.generate_make_db`.
  """
  for sentinel, argv in _GENERATORS:
    if not os.path.exists(os.path.join(package_root, sentinel)):
      continue
    if argv is _MAKE_GENERATOR:
      _LOG.info("Make project detected (%s): make dry-run generator", sentinel)
      return _MAKE_GENERATOR
    # The argv templates may embed SCRATCH_DIR_NAME / DB_FILE_NAME.
    return [
        part.format(SCRATCH_DIR_NAME=SCRATCH_DIR_NAME, DB_FILE_NAME=DB_FILE_NAME)
        for part in argv
    ]
  return None


def _default_runner(argv, cwd, timeout_s, env=None):
  """Real subprocess runner: (returncode, captured stderr).

  A missing generator binary (`FileNotFoundError` — the
  "missing tool on PATH" case) and any other spawn `OSError` degrade
  to ``returncode=None``: the caller treats it like a nonzero exit and
  falls back to heuristic flags. Indexing never hard-fails because the
  tool is absent. ``env`` (when given) is merged over the parent
  environment — the configure-env lever (`cmake_env.compute_cmake_env`).
  """
  merged = None
  if env:
    merged = dict(os.environ)
    merged.update(env)
  try:
    completed = subprocess.run(  # noqa: S603 — fixed argv, no shell
        argv,
        cwd=cwd,
        timeout=timeout_s,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=merged,
    )
  except subprocess.TimeoutExpired as exc:
    return None, _cap(exc.stderr)
  except OSError as exc:
    return None, _cap(str(exc).encode("utf-8", errors="replace"))
  stderr = completed.stderr or b""
  return completed.returncode, _cap(stderr)


def _cap(stderr):
  """Truncate captured output to `MAX_OUTPUT_BYTES`."""
  if len(stderr) > MAX_OUTPUT_BYTES:
    return stderr[:MAX_OUTPUT_BYTES]
  return stderr


def generate_compile_db(package_root,
                        timeout_s=DEFAULT_GENERATE_TIMEOUT_S,
                        runner=None,
                        make_runner=None,
                        env=None):
  """Produce `<package_root>/compile_commands.json`; path or ``None``.

  Runs the project's own configure (cmake, meson, or the make dry-run
  generator, `_GENERATORS`) out-of-source inside
  `<package_root>/.compile-db-scratch`, then moves the freshly written
  DB to the package root — discovery-first (Q4) makes that both the
  artifact and its cache. Every failure mode is soft: missing tool,
  nonzero exit, timeout, invalid/empty JSON, or a DB with no entry for
  a package file all return ``None`` (and leave
  any previous DB untouched). The scratch dir is always removed, also
  on the failure paths, so configure side effects never linger in the
  indexed tree.

  Args:
    package_root: absolute package root.
    timeout_s: wall-clock budget for the configure run.
    runner: injectable `(argv, cwd, timeout_s) -> (returncode|None,
      stderr bytes)`; ``None`` uses the real subprocess (tests inject
      fakes; ``returncode None`` encodes a timeout).
    make_runner: the make-generator equivalent — `(argv, cwd,
      timeout_s) -> (stdout bytes|None, stderr bytes|None, reason|None)`;
      ``None`` uses the real subprocess. The make generator is
      stdout-driven, hence the distinct seam.
    env: extra environment for the configure subprocess (the
      configure-env lever); ``None``/empty inherits the parent
      environment unchanged. Passed to the runner as an ``env=``
      keyword only when non-empty, so injected 3-arg fakes keep
      working untouched.
  """
  root = os.path.realpath(package_root)
  argv = _generator_command(root)
  if argv is None:
    return None
  if argv is _MAKE_GENERATOR:
    # The make dry-run generator has no configure step: it runs
    # `make -Bnkw -j1 --print-directory` in the package root and lowers
    # the printed stream into DB entries — nothing executes, nothing is
    # built, no scratch dir to create or clean up. The DB lands at
    # <root>/compile_commands.json, so the next run discovers it (the
    # same run-to-run cache behavior as the cmake/meson path).
    return _make_db.generate_make_db(root, timeout_s, runner=make_runner)
  scratch = os.path.join(root, SCRATCH_DIR_NAME)
  try:
    os.makedirs(scratch)  # must not pre-exist: stale state would poison it
  except OSError:
    _LOG.warning("Compile-db scratch %s already present, skipping", scratch)
    return None
  try:
    run = runner or _default_runner
    try:
      if env:
        returncode, stderr = run(argv, root, timeout_s, env=env)
      else:
        returncode, stderr = run(argv, root, timeout_s)
    except OSError as exc:
      # Missing generator binary on PATH (or any spawn failure): the
      # soft-fail contract — degrade to heuristic flags.
      returncode, stderr = None, _cap(str(exc).encode("utf-8", errors="replace"))
    if returncode != 0:
      _LOG.warning("Compile-db configure for %s failed (rc=%s, %.200s)", root,
                   returncode, stderr or b"")
      return None
    produced = os.path.join(scratch, DB_FILE_NAME)
    entries = load_compile_db(produced)
    if not entries or not _usable(entries, root):
      _LOG.warning("Compile-db for %s unusable (empty or foreign)", root)
      return None
    _rewrite_scratch_paths(entries, scratch, root)
    target = os.path.join(root, DB_FILE_NAME)
    _write_db(target, entries)
    _LOG.info("Compile-db generated for %s (%d entries)", root, len(entries))
    return target
  finally:
    shutil.rmtree(scratch, ignore_errors=True)


def _rewrite_scratch_paths(entries, scratch, root):
  """Point generated entries at the package root, not the scratch dir.

  cmake absolutizes paths against the configure directory: after the
  scratch dir is removed, `directory` fields and scratch-anchored
  include paths would dangle. Both are rewritten from the scratch
  prefix to the package root, preserving the DB's own relative
  structure (entries reference package files by their package-root
  layout).
  """
  for entry in entries:
    directory = entry["directory"]
    if directory.startswith(scratch + os.sep) or directory == scratch:
      entry["directory"] = root + directory[len(scratch):]
    entry["arguments"] = [
        root + arg[len(scratch):]
        if arg.startswith(scratch + os.sep) or arg == scratch else arg
        for arg in entry["arguments"]
    ]
    file_field = entry["file"]
    if file_field.startswith(scratch + os.sep) or file_field == scratch:
      entry["file"] = root + file_field[len(scratch):]


def _write_db(path, entries):
  """Persist a compilation database atomically (tmp-then-replace)."""
  tmp = f"{path}.tmp-{os.getpid()}"
  try:
    with open(tmp, "w", encoding="utf-8") as handle:
      json.dump(entries, handle, indent=1)
      handle.write("\n")
    os.replace(tmp, path)
  except BaseException:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise


def load_compile_db(path):
  """Parse a compilation database; entries or ``None``.

  Accepts both the `arguments` array form and the legacy single
  `command` string (shlex-split). A malformed or empty file is ``None``,
  never a partial list: callers treat the DB as absent and fall back.
  """
  try:
    with open(path, encoding="utf-8") as handle:
      data = json.load(handle)
  except (OSError, ValueError):
    return None
  if not isinstance(data, list) or not data:
    return None
  entries = []
  for item in data:
    if not isinstance(item, dict):
      return None
    args = item.get("arguments")
    if args is None:
      command = item.get("command")
      if not isinstance(command, str):
        return None
      try:
        args = shlex.split(command)
      except ValueError:
        return None
    if not isinstance(args, list) or not all(isinstance(part, str) for part in args):
      return None
    directory = item.get("directory")
    file_name = item.get("file")
    if not isinstance(directory, str) or not isinstance(file_name, str):
      return None
    entries.append({
        "directory": directory,
        "arguments": args,
        "file": file_name,
    })
  return entries


def _is_source_name(arg):
  """Whether an argv element is an input/output source file name."""
  if arg.startswith("-"):
    return False
  return arg.endswith(_SOURCE_SUFFIXES)


def resolve_flags(arguments):
  """Semantic flags from one DB entry's argv.

  Keeps defines//includes/`-std`/target/`-fno-*`/`-m*` selectors, drops
  build-only flags (`-c`, `-o...`, dep files, `-g/-O`, warnings-as-
  errors, sanitizers, linker flags) and the input/output file names.
  The compiler binary itself (`arguments[0]`) never passes through.
  Session-owned parse options (`-ferror-limit=0`, `PARSE_*`) are
  applied by the caller, not here.
  """
  flags = []
  total = len(arguments)
  index = 1  # arguments[0] is the compiler driver
  while index < total:
    arg = arguments[index]
    following = arguments[index + 1] if index + 1 < total else None
    if arg in _KEEP_TAKING and following is not None:
      flags.extend((arg, following))
      index += 2
      continue
    if arg in _DROP_EXACT or arg.startswith(_DROP_PREFIXES) or _is_source_name(arg):
      # The dep-file trio consumes a following file name.
      index += 2 if arg in ("-MF", "-MT", "-MJ") and following is not None else 1
      continue
    if arg in _DROP_EXACT_GCC_ONLY:
      index += 1
      continue
    if arg.startswith(_KEEP_PREFIXES) or arg in _KEEP_EXACT:
      flags.append(arg)
    index += 1
  return tuple(flags)


def _anchor_flags(flags, directory):
  """Absolute-ize relative include paths in one entry's canonical flags.

  A DB entry's `-I inc` / `-Iinc` is relative to the entry's build
  `directory`; the session child's cwd is not that directory, so the
  canonical (wire) form anchors them absolutely. Already-absolute and
  flag-shaped values pass through untouched.
  """
  anchored = []
  index = 0
  while index < len(flags):
    flag = flags[index]
    following = flags[index + 1] if index + 1 < len(flags) else None
    if following is not None and flag in _PATH_TAKING:
      if not (following.startswith("-") or os.path.isabs(following)):
        anchored.extend((flag, os.path.join(directory, following)))
        index += 2
        continue
    for prefix in _GLUED_PATH_PREFIXES:
      if not flag.startswith(prefix):
        continue
      value = flag[len(prefix):]
      if value and not (value.startswith("-") or os.path.isabs(value)):
        anchored.append(prefix + os.path.join(directory, value))
      else:
        anchored.append(flag)
      break
    else:
      anchored.append(flag)
    index += 1
  return tuple(anchored)


def _anchor_directory(entry, root):
  """The directory relative include dirs resolve against.

  Normally the entry's build `directory`; the workspace root when the
  entry is execroot-anchored (Bazel, see `_entry_rel`) or has a bare
  relative `file` — in both cases the relative paths spell the
  workspace layout.
  """
  directory = entry.get("directory") or root
  raw = entry["file"]
  if os.path.isabs(raw):
    return directory
  probe = os.path.normpath(os.path.join(directory, raw))
  if os.path.exists(probe):
    return directory
  if os.path.exists(os.path.join(root, raw)):
    return root
  return directory


def _entry_rel(entry, package_root):
  """Package-relative path of an entry's TU, or ``None`` when foreign.

  Handles absolute and `directory`-relative `file` fields; TUs outside
  the package root (build dirs, vendored paths) are skipped — they
  cannot anchor a package file.

  Bazel (via `bazel-compile-commands`) anchors entries at the analysis
  *execroot* (`~/.cache/bazel/.../execroot/_main`), which is deleted
  after the run, so the directory-anchored path does not exist. When
  the same relative `file` does exist under the package root, the
  entry is re-anchored there (same relative layout) — this is what
  makes generated Bazel databases usable at all.
  """
  root = os.path.realpath(package_root)
  raw = entry["file"]
  directory = entry["directory"] or root
  path = raw if os.path.isabs(raw) else os.path.normpath(os.path.join(directory, raw))
  if not os.path.exists(path) and not os.path.isabs(raw):
    reanchored = os.path.normpath(os.path.join(root, raw))
    if os.path.exists(reanchored):
      path = reanchored
  try:
    rel = os.path.relpath(os.path.realpath(path), root)
  except ValueError:  # different drive (Windows)
    return None
  if rel.startswith(".."):
    return None
  return rel.replace(os.sep, "/")


def _usable(entries, package_root):
  """Whether at least one entry anchors a package file."""
  return any(_entry_rel(entry, package_root) for entry in entries)


def group_entries(entries,
                  package_root,
                  max_groups=DEFAULT_MAX_GROUPS,
                  on_degradation=None):
  """File -> canonical flags map plus the fallback (representative) set.

  Every package TU with a DB entry maps to its filtered flags. The
  representative set — the most common canonical flag-set in the DB —
  covers headers and `.inc` dispatchers, which never appear in a DB
  (only TUs do): package-wide defines and include dirs are usually
  uniform, so this fixes config-gated headers without per-header
  resolution. When nothing usable remains, the representative is
  ``None`` (the session keeps heuristic flags).

  At `max_groups` groups the tail merges into the largest one (logged)
  — a safety cap against pathological databases, not an expectation.
  """
  cap = max(1, int(max_groups))
  by_flags = {}
  popularity = {}
  root = os.path.realpath(package_root)
  for entry in entries:
    rel = _entry_rel(entry, package_root)
    if rel is None:
      continue
    # Relative include dirs anchor at the directory the entry's `file`
    # resolves against (see `_entry_rel`): normally the build
    # `directory`, but the workspace root for execroot-anchored Bazel
    # databases — their relative `-Imain` spells the WORKSPACE layout,
    # and resolving against the (deleted) execroot would dangle.
    directory = _anchor_directory(entry, root)
    flags = _anchor_flags(resolve_flags(entry["arguments"]), directory)
    popularity[flags] = popularity.get(flags, 0) + 1
    by_flags.setdefault(flags, set()).add(rel)
  if not by_flags:
    return {}, None
  ordered = sorted(by_flags.items(), key=lambda pair: (-len(pair[1]), pair[0]))
  if len(ordered) > cap:
    merged = len(ordered) - cap
    _LOG.warning("Compile-db groups capped at %d (merged %d into the largest)", cap,
                 merged)
    if on_degradation is not None:
      on_degradation("groups-capped",
                     f"{merged} groups merged into the largest beyond cap {cap}")
    largest_flags, largest_files = ordered[0]
    for flags, files in ordered[cap:]:
      largest_files.update(files)
      popularity[flags] = 0
    ordered = ordered[:cap]
    ordered[0] = (largest_flags, largest_files)
  file_flags = {}
  for flags, files in ordered:
    for rel in sorted(files):
      file_flags[rel] = flags
  # Representative set for headers/`.inc` dispatchers (which never
  # appear in a DB): the flag-set of the TU with the SHALLOWEST
  # package-relative path (ties -> most files, then lexicographic).
  # Rationale: the TU closest to the root is the package's core
  # (src/, include/, lib/) — its defines and include dirs are the ones
  # the package's own headers need; the most-common set alone can be
  # an outlier (fmt: test TUs with gtest `-isystem` outnumber the
  # library's src/ TUs).
  def _depth(rel):
    return (rel.count("/"), len(rel), rel)

  core = min((rel for rel in file_flags), key=_depth)
  fallback = file_flags[core]
  return file_flags, fallback


def build_flag_groups(entries,
                      package_root,
                      max_groups=DEFAULT_MAX_GROUPS,
                      on_degradation=None):
  """Wire form for `ParseRequest.flag_groups`, or ``None`` without DB.

  A tuple of ``(flags_tuple, files_tuple)`` pairs; a pair with empty
  ``files`` is the fallback group: "every file not listed elsewhere
  parses with these flags". All elements are plain strings, so the
  value crosses the process boundary untouched.

  ``on_degradation(reason, detail)`` — same contract as
  `resolve_flag_source`; ``groups-capped`` fires when `max_groups`
  merged smaller flag-strings into the representative set (budget caps).
  Note the empty-case distinction: a DB with entries but no usable
  anchors yields ``None`` silently — that path is the *resolver's*
  ``no-entries`` event, not a cap event.
  """
  file_flags, fallback = group_entries(entries,
                                       package_root,
                                       max_groups,
                                       on_degradation=on_degradation)
  if not file_flags or fallback is None:
    # Defensive: `resolve_flag_source` pre-validates usability, so this
    # is reachable only via direct calls with foreign entries.
    if on_degradation is not None:
      on_degradation("no-entries", f"entries={len(entries)}")
    return None
  pairs = []
  grouped = set()
  by_flags = {}
  for rel, flags in file_flags.items():
    by_flags.setdefault(flags, []).append(rel)
  for flags, rels in sorted(by_flags.items(), key=lambda pair: pair[0]):
    pairs.append((flags, tuple(sorted(rels))))
    grouped.update(rels)
  pairs.append((fallback, ()))
  return tuple(pairs)


def resolve_flag_source(package_root,
                        mode="auto",
                        timeout_s=DEFAULT_GENERATE_TIMEOUT_S,
                        max_groups=DEFAULT_MAX_GROUPS,
                        generate=None,
                        on_degradation=None,
                        env=None):
  """Precedence resolver: `(entries, source_name)` or `(None, None)`.

  Order: explicit configured path → discovered
  DB (`<root>`, `<root>/build`, one level up) → generated DB → none.
  A configured explicit path that fails to load logs a warning and
  falls through to discovery, so a typo never hard-fails indexing.

  ``on_degradation(reason, detail)`` — optional callback, invoked once
  at most per call with a stable machine reason so the caller can tally
  the *why* without changing the
  return shape: ``load-failed`` (DB unreadable/invalid), ``no-entries``
  (DB produced but nothing anchors this package), ``generate-failed``
  (no generator, tool failure, or unusable output). ``groups-capped``
  fires separately via `build_flag_groups` when the group budget merged
  smaller flag-sets.
  """
  root = os.path.realpath(package_root)
  if mode == "off":
    return None, None
  degrade = on_degradation or (lambda reason, detail: None)

  def _stage(entries, path):
    """Outcome of one candidate DB: `(entries)` when usable, else the
    `(reason, detail)` describing why it cannot serve this package."""
    if entries is None:
      return None, ("load-failed", path)
    if not _usable(entries, root):
      return None, ("no-entries", path)
    return entries, None

  explicit_miss = None
  if mode not in (None, "auto", ""):
    entries, miss = _stage(load_compile_db(mode), mode)
    if entries is not None:
      return entries, f"explicit:{mode}"
    explicit_miss = miss
    _LOG.warning("Configured compile_commands %s unusable for %s", mode, root)
  discovery_miss = None
  for candidate in (
      os.path.join(root, DB_FILE_NAME),
      os.path.join(root, "build", DB_FILE_NAME),
      os.path.join(os.path.dirname(root), DB_FILE_NAME),
  ):
    entries, miss = _stage(load_compile_db(candidate), candidate)
    if entries is not None:
      return entries, f"discovered:{candidate}"
    if miss is not None and discovery_miss is None:
      discovery_miss = miss
  generation_miss = ("generate-failed", root)
  if mode == "auto":
    produce = generate or generate_compile_db
    if env:
      produced = produce(root, timeout_s=timeout_s, env=env)
    else:
      produced = produce(root, timeout_s=timeout_s)
    if produced:
      entries, miss = _stage(load_compile_db(produced), produced)
      if entries is not None:
        return entries, f"generated:{produced}"
      generation_miss = miss
  # A run that rescues itself downstream never reports the earlier
  # miss. The reported cause is the *final* stage's outcome: a bad
  # explicit path masks everything behind it, and in "auto" mode a
  # missing discovered DB is expected (that is why generation runs),
  # so the generation attempt's outcome is the honest cause.
  if explicit_miss is not None:
    degrade(*explicit_miss)
  elif mode == "auto":
    degrade(*generation_miss)
  elif discovery_miss is not None:
    degrade(*discovery_miss)
  return None, None
