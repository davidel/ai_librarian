"""Reverse include index: declared file -> import-root lane key.

One side table for C++ declaration attribution: maps the realpath of a
resolved include target to the lane root of the spelling that pulled
it in. Built purely from parse-stage evidence — the session's resolve
events (written spelling, includer, resolved realpath) joined against
the import gate's verdicts (raw spelling -> lane key). No AST, no
libclang, no I/O: the index is a dict built in memory per run.

Coverage note (deliberate, not accidental): the TU include stream
folds external->external chains (``Dense`` including ``Core``) into
the package file's target set, so a declaration landing in a header
that no package file includes *directly or through an in-package
chain* resolves to no root. Such calls degrade to "unknown" and leave
the usage surface — never attributed to a wrong root.
"""

#: Flag spellings whose value is an include directory, split and
#: glued forms (mirrors the path-taking grammar in compile_db).
_INCLUDE_FLAG_PREFIXES = ("-I", "-isystem", "-iquote")
_INCLUDE_FLAG_TAKING = frozenset(["-I", "-isystem", "-iquote"])


def include_dirs_from_flags(flags):
  """Include directories named by one flag group, in flag order."""
  dirs = []
  index = 0
  while index < len(flags):
    flag = flags[index]
    if flag in _INCLUDE_FLAG_TAKING:
      if index + 1 < len(flags):
        dirs.append(flags[index + 1])
        index += 2
        continue
    else:
      for prefix in _INCLUDE_FLAG_PREFIXES:
        if flag.startswith(prefix) and len(flag) > len(prefix):
          dirs.append(flag[len(prefix):])
          break
    index += 1
  return dirs


def build_reverse_index(resolve_events, spelling_roots):
  """Realpath-of-declared-file -> lane root, from parse evidence.

  Args:
    resolve_events: session resolve events (``spelling``, ``includer``,
      ``resolved_path`` absolute or None).
    spelling_roots: raw written spelling -> lane root for every
      include the gate classified as external or unresolvable
      (internal/known spellings are deliberately absent: their
      declarations are package-internal or never websearched).

  Returns:
    dict[str, str]: realpath of a resolved include target -> lane
    root. First classification wins on collision (two spellings
    resolving to one header is a package misconfiguration).
  """
  index = {}
  for event in resolve_events:
    if not event.resolved_path:
      continue
    root = spelling_roots.get(event.spelling)
    if root is None:
      continue
    index.setdefault(event.resolved_path, root)
  return index
