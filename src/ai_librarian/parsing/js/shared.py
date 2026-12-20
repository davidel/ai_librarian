"""Helpers shared by the JavaScript and TypeScript adapters.

The npm/Node module-naming convention is one ecosystem convention: a
`.ts` file is imported by the same ladder spellings a `.js` file is,
its package manifest is the same `package.json`, and its bare
specifier roots follow the same npm naming rules. The adapters
therefore share module-name minting, specifier normalization, and
manifest-reading primitives; this module is the honest home for them
(promoted from `js_adapter` privates when TypeScript arrived — a
non-underscore name because two adapters import them).

No tree-sitter imports here: everything is plain path/manifest text
handling so the module stays cheap to import.
"""

import json
import os

__all__ = [
    "EXTENSIONS",
    "NON_IMPORT_ROOT_DIRS",
    "RELATIVE_SUFFIXES",
    "js_module_name",
    "package_json",
    "root_of_spec",
    "strip_relative_suffix",
    "unquote",
    "valid_root",
]

#: File extensions shared by the JS-family adapters. ``.jsx`` is gated
#: on the grammar smoke test (tree-sitter-javascript parses JSX
#: natively); TypeScript adds its own extensions in its adapter.
EXTENSIONS = (".js", ".mjs", ".cjs", ".jsx")

#: Relative-specifier extension variants, tried in Node's resolution
#: order (explicit extensions first, then ``index.*`` in the dir).
RELATIVE_SUFFIXES = ("", ".js", ".mjs", ".cjs", ".jsx", "/index.js", "/index.mjs",
                     "/index.cjs")

#: Directory segments that hold no importable code for JS-family
#: trees: tests, docs, build output, dependency snapshots. Matched by
#: name at the import-root level only (mirrors the Python adapter's
#: ladder).
NON_IMPORT_ROOT_DIRS = frozenset([
    "test",
    "tests",
    "spec",
    "__tests__",
    "node_modules",
    "dist",
    "build",
    "coverage",
    "docs",
    "doc",
    "examples",
    "example",
    "scripts",
    "script",
    "benchmarks",
    "bench",
])


def package_json(package_root):
  """Parse ``package.json`` at ``package_root``; tolerant of malformed.

  Returns the decoded dict, or ``None`` when the file is missing or
  not valid JSON — detection evidence is best-effort by design, and a
  broken manifest must never abort a run.
  """
  path = os.path.join(package_root, "package.json")
  try:
    with open(path, "rb") as handle:
      data = json.loads(handle.read().decode("utf-8", errors="replace"))
  except (OSError, ValueError):
    return None
  return data if isinstance(data, dict) else None


def root_of_spec(spec):
  """Package root of one bare npm specifier (scope-aware).

  ``lodash`` → ``lodash``; ``lodash/debounce`` → ``lodash``;
  ``@babel/core`` → ``@babel/core``; ``@babel/core/lib/x`` →
  ``@babel/core``.
  """
  if spec.startswith("@"):
    return "/".join(spec.split("/")[:2])
  return spec.split("/")[0]


def valid_root(name):
  """Whether ``name`` can be the first segment of an import root.

  Bare npm names start with alphanumerics; scoped names start with
  ``@`` (``@babel/core``) and are valid roots spanning two segments.
  """
  return bool(name) and (name[0].isalnum() or (name.startswith("@") and "/" in name))


def js_module_name(rel_path, extensions=EXTENSIONS):
  """`/`-joined module name for one JS-family file path.

  Extension stripped, ``index`` collapsed to its directory (a
  directory's ``index.js`` IS the directory in Node's resolution):
  ``src/lib/index.js`` → ``src/lib``; ``util.js`` → ``util``. Raw
  path segments are kept (JS-family module names are `/`-paths, never
  dotted) with the ``src/`` prefix stripped to match anchor roots.

  ``extensions`` is the claiming adapter's extension table (TS strips
  ``.ts/.tsx/.mts/.cts/.d.ts``; ``.d.ts`` is probed before ``.ts`` so
  a declaration file keeps no double suffix).
  """
  stripped = rel_path
  if stripped.startswith("src/"):
    stripped = stripped[len("src/"):]
  for ext in extensions:
    if stripped.endswith(ext):
      stripped = stripped[:-len(ext)]
      break
  parts = [part for part in stripped.split("/") if part]
  if len(parts) > 1 and parts[-1] == "index":
    # ``index`` collapses to its *directory* (Node resolution), but a
    # top-level ``index.js`` keeps its stem: an empty module name is
    # not a stable symbol prefix.
    parts = parts[:-1]
  return "/".join(parts)


def strip_relative_suffix(spec):
  """Normalize a relative specifier to its extension-less body.

  ``./x.js`` → ``./x``; ``./lib/index.js`` → ``./lib`` (``index``
  collapses to its directory, matching Node's directory resolution
  and the `local_module_names` anchors). An extension-less spelling
  passes through unchanged.
  """
  body = spec
  for suffix in sorted(RELATIVE_SUFFIXES[1:], key=len, reverse=True):
    if not body.endswith(suffix):
      continue
    stripped = body[:-len(suffix)]
    if stripped.endswith("/index") or stripped == "./index":
      stripped = stripped[:-len("index")]
    return stripped
  return body


def unquote(text):
  """Strip surrounding quotes from an import source string node."""
  text = text.strip()
  if len(text) >= 2 and text[0] in "\"'" and text[-1] == text[0]:
    return text[1:-1]
  return text
