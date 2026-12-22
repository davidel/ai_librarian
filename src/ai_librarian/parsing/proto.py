"""Wire contract between the indexing pipeline and libclang children.

The parent process never loads libclang: one request = one package,
handled by a freshly spawned child that builds its own
``ClangBackend``/``ClangSession``, parses AND walks the package, and
returns plain data. Live AST, cursor, or session objects never cross
the boundary — every type defined here is a picklable namedtuple of
strings, numbers, and plain lists/dicts.

This module must stay importable without libclang and must not import
anything from ``clang`` or the rest of ``ai_librarian.parsing`` (the
module-hygiene tripwire enforces both): it is the shared vocabulary of
both sides of the process boundary and must remain dependency-free.
"""

from collections import namedtuple

#: Result of one package parse. All fields are plain data; ``backend``
#: is a provenance STRING (e.g. "clang-session"), never a live object.
ParseOutcome = namedtuple(
    "ParseOutcome",
    [
        "symbols", "resolve_events", "imports_by_file", "parse_time_s", "backend",
        "tus_parsed", "files_covered", "headers_by_file", "packages_by_file",
        "file_status_by_path"
    ],
    defaults=[None, 0, 0, None, None, None],
)

#: Per-file processing status from a worker-backed session. Membership
#: is child-stated, never parent-inferred: a file absent from this map
#: was NOT seen by the child and is a real coverage gap. Reasons:
#:   checked            — type-checked, records emitted above
#:   build-tag-excluded — the toolchain itself excludes the file
#:                        (//go:build, GOOS/GOARCH, filename suffixes)
#:   symbol-free        — checked but legitimately declares nothing the
#:                        symbol vocabulary models (e.g. vars only)
#:   selection-unknown  — the child could not determine file selection
FileStatus = namedtuple("FileStatus", ["reason", "diags"], defaults=[0])

#: One ``#include`` resolution event. ``resolved_path`` is the absolute
#: file the spelling landed on, or None when unresolved (verdict
#: evidence for the include gate).
ResolveEvent = namedtuple("ResolveEvent",
                          ["spelling", "includer", "resolved_path", "diagnosed"],
                          defaults=[False])

#: The request side of the contract. ``package_root`` is the absolute
#: include root; ``files`` the package-relative file list to cover;
#: ``texts_by_rel`` the optional structural-pass text snapshot driving
#: the umbrella include-graph scan without disk re-reads; ``cache_dir``
#: the optional AST persistence directory. Paths and strings only.
#:
#: ``flag_groups`` carries the resolved compile_commands.json flags as
#: ``(flags_tuple, files_tuple)`` pairs (plain data across the spawn
#: boundary): a file listed in a pair parses with those flags; files in
#: the empty-files pair use the representative/fallback set; files in
#: no pair fall back to the session's heuristic wrapper flags.
#: ``None`` keeps the heuristic flags for every file.
#:
#: ``flags_schema`` partitions the clang cache: ``None`` = heuristic
#: wrapper flags (schema tag omitted so existing heuristic cache
#: entries stay valid), ``"cdb-v1"`` = flags from compile_commands.json
#: v1 semantics. Bumping the tag invalidates only the DB-flag caches.
#: With environment headers active, ``ParseStage`` appends
#: ``+env-<digest>``, the digest identifying the header-dir set, so a
#: cache built without those headers is never reused with them.
#:
#: ``include_dirs`` carries environment-folder header directories as
#: plain absolute path strings; the child appends each as ``-isystem``
#: to the wrapper argv. Default ``()`` keeps old constructions valid.
#:
#: ``backend`` is the routing discriminator: ``"clang"`` (default,
#: existing callers) or ``"slang"`` for the SystemVerilog session. The
#: SV-native fields ``defines`` (raw ``+define+`` texts) and
#: ``sv_include_dirs`` (filelist ``+incdir+`` dirs, package-relative)
#: ride along with defaults so clang callers are untouched; the slang
#: branch reads files from disk under ``package_root`` (``files`` is
#: the ordered cover list — manifest order verbatim, sorted fallback).
ParseRequest = namedtuple(
    "ParseRequest",
    [
        "package_root", "files", "texts_by_rel", "cache_dir", "flag_groups",
        "flags_schema", "include_dirs", "backend", "defines", "sv_include_dirs"
    ],
    defaults=[None, None, None, None, (), "clang", (), ()],
)

#: Why the child produced no outcome.
#:   crash     — the process died (segfault, OOM kill, ...); ``detail``
#:               carries the exitcode or the pipe-level error.
#:   exception — the child raised; ``detail`` is the formatted traceback.
#:   hang      — no heartbeat for the idle timeout; ``detail`` names the
#:               file the child was last making progress on.
ParseFailure = namedtuple("ParseFailure", ["reason", "detail"])

REASON_CRASH = "crash"
REASON_EXCEPTION = "exception"
REASON_HANG = "hang"

#: One-of envelope from the child: exactly one side is set. Keeping the
#: union explicit makes the parent's dispatch total — a reply with both
#: sides unset (mid-pickle process death) decodes as crash evidence.
Reply = namedtuple("Reply", ["outcome", "failure"])


def success(outcome):
  """Wrap a ParseOutcome as a complete reply."""
  return Reply(outcome=outcome, failure=None)


def failure(reason, detail):
  """Wrap a ParseFailure as a complete reply."""
  return Reply(outcome=None, failure=ParseFailure(reason, detail))
