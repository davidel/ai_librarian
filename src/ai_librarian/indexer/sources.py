"""Filesystem scanning for the indexer: workspace walk + file stamps.

Owns the contract for which directories are excluded from indexing
(`source_loader` ignore rules, `.gitignore`, and the clang session's
artifact directory) so user-ignored directories and session
bookkeeping never enter the index or the usage census.
"""

import os

from ai_librarian.indexer.source_loader import gitignore_dirs, is_ignored_dir

#: Directory name the session persists its AST artifacts under
#: (colocated with the index store). Its wrapper files are session
#: bookkeeping; when the store sits inside the indexed workspace the
#: walk must never treat them as package sources.
SESSION_CACHE_DIRNAME = "clang-session"


def session_cache_dir_for_store(store):
  """AST persistence dir colocated with the index store, or `None`.

  A non-`:memory:` sqlite backend reuses its directory; stores
  without a filesystem path get no session cache.
  """
  path = getattr(store, "path", None)
  if path in (None, "", ":memory:"):
    return None
  return os.path.join(os.path.dirname(os.path.realpath(path)), SESSION_CACHE_DIRNAME)


def walk_source_files(workspace):
  """Package-root-relative paths of all files, sorted, caches skipped.

  Skips the loader's `_IGNORED_DIRS`, the session's cache directory,
  and the package root's `.gitignore` rules (`gitignore_dirs`), so
  user-ignored directories and session bookkeeping never enter the
  index or the usage census.
  """
  gitignore = gitignore_dirs(workspace)
  for current, dirs, files in os.walk(workspace):
    dirs[:] = sorted(d for d in dirs
                     if not is_ignored_dir(d, gitignore) and d != SESSION_CACHE_DIRNAME)
    for name in sorted(files):
      full = os.path.join(current, name)
      rel = os.path.relpath(full, workspace).replace(os.sep, "/")
      yield rel, full


def file_stamp(full_path):
  """Size/mtime stamp for one file, for per-file parse-skips and logs."""
  stat = os.stat(full_path)
  return {"size": stat.st_size, "mtime": stat.st_mtime_ns}
