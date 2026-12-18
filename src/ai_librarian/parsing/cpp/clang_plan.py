"""Covering-plan heuristics for the single-session libclang path.

Which files try to serve as the covering TU (umbrella_candidates over
the include graph), how flag partitions split the plan, how files are
grouped into aggregate wrapper TUs, and the argv each wrapper parses
with. Pure path/text reasoning — no libclang imports here, so plan
building stays testable without a toolchain.
"""

import hashlib
import os

from ai_librarian.parsing.cpp.clang_cache import _directive_scan

#: Wrapper batch size: files per aggregate wrapper TU.
_BATCH_SIZE = 32

#: File extensions the session covers (headers AND sources: a .cpp is
#: itself an includer whose unresolved spellings are verdict evidence).
_SOURCE_SUFFIXES = (".h", ".hpp", ".hh", ".hxx", ".cc", ".cpp", ".cxx", ".c", ".inc")

#: Wrapper-filename mark: the aggregate wrapper TU the session parses
#: (outside the package root, under the cache dir) is bookkeeping, not
#: a package file — the walk filters it by this prefix.
_WRAPPER_PREFIX = "__ai_librarian_session_"


def _wrapper_name(rel_path):
  """Deterministic wrapper filename for one package-relative file."""
  digest = hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:12]
  return f"{_WRAPPER_PREFIX}{digest}.cpp"


def _read_file_text(package_root, rel):
  """One file's text, or None when unreadable ( vanished / binary)."""
  try:
    with open(os.path.join(package_root, rel), encoding="utf-8",
              errors="replace") as handle:
      return handle.read()
  except OSError:
    return None


def _include_graph(package_root, files, texts_by_rel=None):
  """Package include graph from written directives: (out_degree, popularity).

  ``out_degree`` maps each file to the number of *distinct* package
  files its includes reference (dedup — repeated includes of the same
  header inflate nothing); ``popularity`` maps each file to the number
  of distinct files that reference it (reverse degree). Spellings are
  matched on the bare path (quotes/brackets stripped); only refs that
  actually point at package files count — system or unknown spellings
  inflate nothing.

  ``texts_by_rel`` is the structural pass's text snapshot (every file
  was read exactly once); missing entries are read from disk here —
  the scan is one cheap pass over source text, never a parse.
  """
  file_set = set(files)
  targets_by_file = {}
  for rel in sorted(file_set):
    text = (texts_by_rel or {}).get(rel)
    if text is None:
      text = _read_file_text(package_root, rel)
    if not text:
      continue
    targets = set()
    for _no, raw, _angle in _directive_scan(text):
      path = raw.strip().strip('"<>').strip()
      if path in file_set:
        targets.add(path)
    if targets:
      targets_by_file[rel] = targets
  out_degree = {rel: len(targets) for rel, targets in targets_by_file.items()}
  popularity = {}
  for targets in targets_by_file.values():
    for target in targets:
      popularity[target] = popularity.get(target, 0) + 1
  return out_degree, popularity


def umbrella_candidates(package_root, files, texts_by_rel=None):
  """Files to try as the first covering TU, best-first.

  Pure include-graph heuristics, cheapest evidence first:

  1. Max out-degree (see :func:`_include_graph`): the file whose
     includes name the most package siblings — a true umbrella by
     construction, generalizing ``absl/absl.h`` and ``pybind11.h``
     without hard-coding any ecosystem layout.
  2. Package-namesake: the file whose stem matches the package
     directory name (``fmt/fmt.h``-style root headers), when the graph
     is silent.
  3. Popularity: the file most included by others (reverse-include
     degree from the same graph).
  4. Lexical remainder.

  Args:
    package_root: Absolute workspace root (include root).
    files: Package-relative file paths to order.
    texts_by_rel: Optional source snapshot (``{rel: text}``) from the
      structural pass; the graph falls back to reading disk otherwise.
  """
  file_set = set(files)
  candidates = []
  chosen = set()

  # 1. Umbrella by out-degree: highest fanout first (ties lexical).
  out_degree, popularity = _include_graph(package_root, file_set, texts_by_rel)
  for rel in sorted(out_degree, key=lambda item: (-out_degree[item], item)):
    candidates.append(rel)
    chosen.add(rel)

  # 2. Package-namesake header (stem == package dir stem).
  pkg_stem = os.path.basename(os.path.normpath(package_root))
  for rel in sorted(file_set):
    stem = os.path.splitext(os.path.basename(rel))[0]
    if rel not in chosen and stem == pkg_stem:
      candidates.append(rel)
      chosen.add(rel)

  # 3. Popularity: most-included files from the same graph, high to low.
  for rel in sorted((item for item in popularity if item not in chosen),
                    key=lambda item: (-popularity[item], item)):
    candidates.append(rel)
    chosen.add(rel)

  # 4. Lexical remainder.
  candidates.extend(rel for rel in sorted(file_set) if rel not in chosen)
  return candidates


def _wrapper_args(root, flags, include_dirs=()):
  """Wrapper TU argv for one flag partition.

  Base is the heuristic wrapper argv (``-x c++ -std=c++17 -I{root}
  -I{parent} -ferror-limit=0``); ``flags`` (compile_commands.json
  semantic flags) extend it. A DB-provided ``-std`` replaces the
  heuristic ``-std=c++17`` (clang keeps the last ``-std``; passing both
  invites confusion in diagnostics). The structural args stay
  session-owned: ``-ferror-limit=0`` always, ``-I{root}`` so
  unresolved spellings of package files keep surfacing as gate
  evidence, and ``-x c++`` forced for header/umbrella wrappers.

  ``include_dirs`` (environment-folder header dirs, layer B.4.2)
  append as ``-isystem`` pairs after the semantic flags: they only
  add resolution for otherwise-missing headers and never outrank a
  project's own ``-I``/``-D`` categories.
  """
  args = ["-x", "c++"]
  if not any(flag == "-std" or flag.startswith("-std=") for flag in flags):
    args.append("-std=c++17")
  args.extend(flags)
  for include_dir in include_dirs or ():
    args.extend(["-isystem", include_dir])
  args.extend([
      f"-I{root}",
      # Workspaces named like include roots (pybind11's
      # ``include/pybind11``) resolve their own ``<pybind11/...>``
      # spellings one level up — the per-file backend already parses
      # against the parent dir, so the session adds ``-I{parent}`` too.
      f"-I{os.path.dirname(root)}",
  ])
  # Conventional header root: workspaces keeping headers under
  # ``include/`` write their directives include-root-relative; the
  # search path must cover it (layout convention, not a manifest claim).
  conventional = os.path.join(root, "include")
  if os.path.isdir(conventional):
    args.append(f"-I{conventional}")
  args.extend([
      # Unresolved-include diagnostics must survive semantic noise in
      # the closure: clang's default error limit aborts the parse
      # before it ever reports them.
      "-ferror-limit=0",
  ])
  return args


def _partition_plan(plan, flag_groups):
  """Split the covering plan into flag-affine partitions.

  Returns ``[(flags, files_in_plan_order), ...]``. ``flag_groups=None``
  yields exactly one heuristic partition holding ``plan`` itself, so
  plan order and batching are byte-identical to the pre-flags session.
  Files named in a group parse with that group's flags; unnamed files
  take the empty-files (representative) group's flags, or the
  heuristic baseline when no representative group is present.
  """
  if not flag_groups:
    return [((), plan)]
  files_flags = {}
  fallback_flags = ()
  for flags, files in flag_groups:
    canonical = tuple(flags)
    if files:
      for rel in files:
        files_flags[rel] = canonical
    else:
      fallback_flags = canonical
  grouped = {}
  for rel in plan:
    grouped.setdefault(files_flags.get(rel, fallback_flags), []).append(rel)
  return [(flags, grouped[flags]) for flags in sorted(grouped, key=lambda item: (item,))
         ]


def _batches(plan, covered, chunk=_BATCH_SIZE):
  """Groups of uncovered files for aggregate wrapper TUs (order kept)."""
  batch = []
  for rel in plan:
    if rel in covered:
      continue
    batch.append(rel)
    if len(batch) == chunk:
      yield batch
      batch = []
  if batch:
    yield batch
