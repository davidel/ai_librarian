"""Makefile dry-run generator for `compile_commands.json`.

Phase 3 of docs/USE_COMPILE_COMMANDS.md: Makefile-based projects (no
CMakeLists.txt / meson.build / Bazel sentinel) get their DB by parsing
GNU make's *dry-run* output. The contract is: expand the dependency
graph, never execute — `make -Bnkw -j1 --print-directory` prints every
recipe line the build would run (all variables already expanded)
without running any compiler; the printed stream is parsed, never
re-spawned.

Runs in the *parent* only, like the rest of the flag-source lane.
Every failure mode is soft: missing `make`, timeout, nonzero exit with
no usable output, unparsable lines — each degrades to ``None`` and the
resolver reports the existing `generate-failed` reason. No new
taxonomy reasons, no heuristic-flag behavior change.

Known limits (doc §4): recursion works for `$(MAKE)` recipe lines only
(GNU make executes them even under `-n`, with `-nw` inherited via
MAKEFLAGS); a literal `make -C sub` line is printed but not executed,
so its TUs are missed. Expansion-time `$(shell ...)` executes —
inherent to `-n`, same for every dry-run tool including compiledb.
"""

# Parent-only module. Import hygiene for spawned workers: stdlib only —
# this module must never pull in libclang or any heavy dependency.
import json
import logging
import os
import re
import shlex
import subprocess

_LOG = logging.getLogger("ai_librarian.parsing.make_db")

#: Re-entry point from `compile_db.resolve_flag_source` (§3 precedence:
#: explicit > discovered > generated). `resolve_flag_source(...,
#: generate=generate_make_db)` consumes the same DB shape as every
#: other generator — the DB is written to the package root, so the next
#: run *discovers* it and generation acts as its own cache.
DB_FILE_NAME = "compile_commands.json"

#: The dry-run invocation — compiledb's exact recipe, verified: `-B`
#: unconditional targets (filesystem reads do not stop the walk), `-n`
#: print-don't-execute, `-k` keep going after per-rule errors, `-w`
#: directory markers (the parser's cwd source), `-j1` so nested
#: Entering/Leaving markers stay deterministic.
MAKE_DRY_RUN_FLAGS = ("-Bnkw", "-j1", "--print-directory")

DEFAULT_TIMEOUT_S = 180

#: Env vars removed from the child's environment: MAKEFLAGS/MFLAGS could
#: carry user `-j`/`--eval`/silent that breaks the parse contract.
#: LC_ALL/LANGUAGE pin the locale so the Entering/Leaving markers are
#: English regardless of the host locale.
_STRIP_ENV = ("MAKEFLAGS", "MFLAGS")
_LOCALE_ENV = {"LC_ALL": "C", "LANGUAGE": "C"}

#: Cap on captured stream bytes, mirroring `compile_db.MAX_OUTPUT_BYTES`,
#: so a chatty broken project cannot balloon the parent's memory.
MAX_OUTPUT_BYTES = 1 << 20

#: Source extensions that identify a translation unit. Headers are
#: deliberately absent: a dry-run entry names the TU the compiler would
#: compile, never an included header.
_TU_SUFFIXES = (
    ".c",
    ".cc",
    ".cpp",
    ".cxx",
    ".c++",
    ".C",
    ".i",
    ".ii",
    ".m",
    ".mm",
)

#: Dependency-file selectors whose following argument is a dep-file
#: name, never the TU (mirrors `compile_db._DROP_EXACT`).
_DEP_TAKING = frozenset(["-MF", "-MT", "-MJ"])

#: `make[2]: Entering directory '/abs'` — GNU make with `-w`, bracket
#: quoting on older releases.
_DIRECTORY_MARK = re.compile(
    r"^make(?:\[\d+\])?: (Entering|Leaving) directory ['\[](.+)['\]]$")

#: Any other `make...:` line is make talking (up-to-date notices, rule
#: errors, jobserver warnings) — never a recipe line. Must be checked
#: only after `_DIRECTORY_MARK`.
_MAKE_NOISE = re.compile(r"^make(?:\[\d+\])?:")


def generate_make_db(package_root, timeout_s=DEFAULT_TIMEOUT_S, runner=None):
  """Produce `<package_root>/compile_commands.json`; path or ``None``.

  Runs the make dry run inside `package_root` and parses the stream
  into DB entries. Nothing from the stream is executed; nothing is
  built; no artifacts are left behind.
  """
  argv = ["make"] + list(MAKE_DRY_RUN_FLAGS)
  stdout, stderr, reason = _run_make(argv, package_root, timeout_s, runner)
  if stdout is None:
    if reason:
      _LOG.warning("%s: make dry run failed: %s", package_root, reason)
    return None
  entries, dropped = _parse_stream(stdout, package_root)
  if not entries:
    _LOG.warning("%s: no usable recipe lines (%s)", package_root, reason or "rc=0")
    return None
  if reason:
    # Partial success: -k swallowed per-rule errors but yielded TUs.
    _LOG.warning("%s: partial success (%s)", package_root, reason)
  if stderr:
    _LOG.warning("%s: make stderr: %s", package_root, _tail_text(stderr))
  _LOG.info("%s: make dry run yielded %d entries (%d lines dropped)", package_root,
            len(entries), dropped)
  path = os.path.join(package_root, DB_FILE_NAME)
  try:
    _write_db(path, entries)
  except OSError as exc:
    _LOG.warning("%s: could not write %s: %s", package_root, DB_FILE_NAME, exc)
    return None
  return path


def _run_make(argv, package_root, timeout_s, runner):
  """Run the dry run; `(stdout, stderr, reason)`.

  `reason` is ``None`` on rc 0, a short string otherwise; `stdout` is
  ``None`` only when the run could not happen at all. `runner` is the
  make-specific injection seam (tests): `runner(argv, cwd, timeout_s)`
  with the same soft-failure contract.
  """
  if runner is None:
    env = dict(os.environ)
    for key in _STRIP_ENV:
      env.pop(key, None)
    env.update(_LOCALE_ENV)
    runner = _default_runner(env)
  try:
    return runner(argv, package_root, timeout_s)
  except Exception as exc:  # a broken injection must not crash indexing
    _LOG.warning("%s: make dry-run runner crashed: %s", package_root, exc)
    return None, None, "runner crashed"


def _default_runner(env):
  """Build the real subprocess runner, closed over the hardened env."""

  def run(argv, cwd, timeout_s):
    try:
      completed = subprocess.run(argv,
                                 cwd=cwd,
                                 env=env,
                                 capture_output=True,
                                 timeout=timeout_s)
    except FileNotFoundError:
      return None, None, "no make on PATH"
    except subprocess.TimeoutExpired:
      return None, None, f"timeout after {timeout_s}s"
    except OSError as exc:
      return None, None, f"make failed: {exc}"
    reason = None
    if completed.returncode != 0:
      reason = f"rc={completed.returncode}"
    return _cap_bytes(completed.stdout), _cap_bytes(completed.stderr), reason

  return run


def _cap_bytes(data):
  if data is not None and len(data) > MAX_OUTPUT_BYTES:
    return data[:MAX_OUTPUT_BYTES]
  return data


def _tail_text(data):
  text = data.decode("utf-8", errors="replace")
  if len(text) > 200:
    return text[-200:]
  return text


def _parse_stream(stdout, package_root):
  """Stream → `(entries, dropped_lines)`.

  Stack semantics: `Entering 'X'` pushes X (make has descended into X);
  `Leaving 'X'` pops (make is back in the enclosing directory). Each
  recipe line is parsed independently — a leading `cd X` applies to
  that line only, never across lines.
  """
  entries = []
  dropped = 0
  stack = []
  directory = package_root
  for raw in stdout.decode("utf-8", errors="replace").splitlines():
    line = raw.strip()
    if not line:
      continue
    mark = _DIRECTORY_MARK.match(line)
    if mark:
      if mark.group(1) == "Entering":
        stack.append(os.path.normpath(mark.group(2)))
        directory = stack[-1]
      elif stack:
        stack.pop()
        directory = stack[-1] if stack else package_root
      continue
    if _MAKE_NOISE.match(line):
      dropped += 1
      continue
    argv = _split_line(line)
    if argv is None:
      dropped += 1
      continue
    line_dir, cmd = _cd_scope(argv, directory, package_root)
    if cmd is None:
      dropped += 1
      continue
    for token in _tu_tokens(cmd):
      entries.append({
          "directory": line_dir,
          "arguments": cmd,
          "file": token,
      })
  return entries, dropped


def _split_line(line):
  """One echoed recipe line → argv, or ``None`` when unparsable."""
  try:
    return shlex.split(line, posix=True)
  except ValueError:
    return None


def _cd_scope(argv, current, package_root):
  """Resolve a leading `cd` for this line only: `(directory, cmd)`.

  `cmd` is ``None`` for lines with no command after the `cd` (a bare
  `cd X`, or `cd X` followed only by separators). The enclosing
  `current` is never mutated — each printed line is its own shell.
  """
  if argv and argv[0] == "cd" and len(argv) >= 2:
    for index in range(2, len(argv)):
      if argv[index] in ("&&", ";"):
        target = argv[1]
        if os.path.isabs(target):
          directory = os.path.normpath(target)
        else:
          directory = os.path.normpath(os.path.join(current, target))
        return directory, argv[index + 1:]
    return current, None
  return current, argv


def _tu_tokens(argv):
  """Tokens that name a translation unit on this command line.

  Flags are skipped; the argument consumed by `-o`/`-MF`/`-MT`/`-MJ` is
  never a TU; shell variables (`$f`), unexpanded globs (`*.c`) and
  flag-looking tokens never name a TU. A line may name several TUs —
  one entry per token (same as compiledb).
  """
  tokens = []
  skip_next = False
  for token in argv:
    if skip_next:
      skip_next = False
      continue
    if token in ("-o",) or token in _DEP_TAKING:
      skip_next = True
      continue
    if token.startswith("-"):
      continue
    if _is_tu_name(token):
      tokens.append(token)
  return tokens


def _is_tu_name(token):
  if token.startswith(("-", "$")):
    return False
  if "*" in token or "?" in token:
    return False
  name = os.path.basename(token)
  return name.endswith(_TU_SUFFIXES)


def _write_db(path, entries):
  """Persist atomically (tmp-then-replace), same shape as compile_db."""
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
