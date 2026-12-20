"""Tests for the JavaScript tree-sitter adapter.

Everything runs offline: sources are strings fed straight to the
adapter, no LLM. Adapters are path-bound, so the helpers bind one
shared empty temp root per module — empty trees detect no roots,
which is exactly the rootless-naming convention these extraction
tests pin (mirrors ``test_parsing_python.py``).
"""

from ai_librarian.parsing.js.js_adapter import (
    JsAdapter,
    _js_module_name,
    _read_package_json,
    _root_of_spec,
    _workspace_specs,
)
from ai_librarian.parsing.language_registry import ensure_registered

from .conftest import parse_one, rootless_adapter


def _extract(source):
  return parse_one(JsAdapter, "src/index.js", source)


def _symbols(source):
  return [s for s in _extract(source).symbols if s.kind != "global"]


# ---------------------------------------------------------------------------
# Registration / routing
# ---------------------------------------------------------------------------


def test_get_adapter_routes_js_files():
  from ai_librarian.parsing.language_registry import get_adapter

  ensure_registered()

  assert get_adapter("a/b/index.js") is JsAdapter
  assert get_adapter("a/b/server.mjs") is JsAdapter
  assert get_adapter("a/b/legacy.cjs") is JsAdapter
  assert get_adapter("a/b/Widget.jsx") is JsAdapter
  assert get_adapter("a/b/mod.py") is not JsAdapter
  assert get_adapter("a/b/readme.txt") is None


# ---------------------------------------------------------------------------
# Import grammar: roots, scopes, builtins, relative
# ---------------------------------------------------------------------------


def test_import_roots_bare_and_scoped():
  assert JsAdapter.import_roots("lodash") == ("lodash",)
  assert JsAdapter.import_roots("lodash/debounce") == ("lodash",)
  assert JsAdapter.import_roots("@babel/core") == ("@babel/core",)
  # Subpaths never extend a scoped root.
  assert JsAdapter.import_roots("@babel/core/lib/transform") == ("@babel/core",)


def test_import_roots_node_scheme_and_relative():
  assert JsAdapter.import_roots("node:fs/promises") == ("fs",)
  assert JsAdapter.import_roots("node:fs") == ("fs",)
  # Relative specifiers yield the body path for the local ladder
  # (like C++ quoted includes), never the empty tuple.
  assert JsAdapter.import_roots("./utils.js") == ("./utils",)
  assert JsAdapter.import_roots("../lib/index.js") == ("../lib",)


def test_normalize_root_folds_case_only():
  assert JsAdapter.normalize_root("Lodash") == "lodash"
  # Dashes are NOT folded: npm names are distinct identities.
  assert JsAdapter.normalize_root("my-pkg") == "my-pkg"
  assert JsAdapter.normalize_root("@Scope/Pkg") == "@scope/pkg"


def test_lane_key_prefix_and_ownership():
  assert JsAdapter.lane_key("lodash/debounce") == "js:lodash"
  assert JsAdapter.lane_key("@babel/core") == "js:@babel/core"
  assert JsAdapter.owns_lane_key("js:lodash")
  assert JsAdapter.owns_lane_key("js:@babel/core")
  assert not JsAdapter.owns_lane_key("cpp:boost")
  assert not JsAdapter.owns_lane_key("lodash")


def test_is_builtin_import_node_scheme_and_bare():
  assert JsAdapter.is_builtin_import("node:fs", ("fs",))
  assert JsAdapter.is_builtin_import("fs", ("fs",))
  assert JsAdapter.is_builtin_import("node:fs/promises", ("fs",))
  assert not JsAdapter.is_builtin_import("./fs.js", ("./fs",))
  assert not JsAdapter.is_builtin_import("lodash", ("lodash",))


# ---------------------------------------------------------------------------
# Relative-specifier candidate resolution (the local ladder)
# ---------------------------------------------------------------------------


def test_include_candidates_extension_ladder():
  candidates = JsAdapter.include_candidates("./utils", "src/index.js")
  assert candidates[0] == "src/utils"
  assert "src/utils.js" in candidates
  assert "src/utils.mjs" in candidates
  assert "src/utils.cjs" in candidates
  assert "src/utils.jsx" in candidates


def test_include_candidates_index_collapses_to_dir():
  candidates = JsAdapter.include_candidates("./lib/index.js", "src/main.js")
  assert "src/lib/index.js" in candidates
  assert "src/lib" in candidates


def test_include_candidates_escaping_joins_dropped():
  # ../ past the package root is dropped, never offered.
  candidates = JsAdapter.include_candidates("../../etc.js", "src/a/b.js")
  assert all(not c.startswith("../") for c in candidates)


def test_include_candidates_ignores_bare_specifiers():
  assert JsAdapter.include_candidates("lodash", "src/index.js") == ()


def test_resolve_file_relative_sibling():
  resolved = JsAdapter.resolve_file_relative("./helper.js", "src/lib/mod.js")
  # Extension stripped: the result is the module anchor the gate
  # matches against `local_module_names` (``lib`` for ``lib/index.js``).
  assert resolved == "src/lib/helper"
  assert JsAdapter.resolve_file_relative("../a.js", "src/lib/mod.js") == \
      "src/a"
  # Escaping the package has no honest path.
  assert JsAdapter.resolve_file_relative("../../etc.js", "lib/mod.js") is None
  # Bare specifiers are not file-relative.
  assert JsAdapter.resolve_file_relative("lodash", "src/x.js") is None


# ---------------------------------------------------------------------------
# Builtin / known-module tables
# ---------------------------------------------------------------------------


def test_builtin_roots_curated_core_modules():
  for name in ("fs", "path", "http", "util", "child_process", "zlib"):
    assert name in JsAdapter.BUILTIN_ROOTS
  # npm packages are never builtins.
  assert "lodash" not in JsAdapter.BUILTIN_ROOTS


def test_known_modules_classify():
  from ai_librarian.parsing.language_registry import profile_for_language

  profile = profile_for_language("js")
  assert profile.classify_module("lodash").name == "KNOWN"
  assert profile.classify_module("@babel/core").name == "KNOWN"
  # Lane-key shape decoded defensively (the cpp:boost gap).
  assert profile.classify_module("js:lodash").name == "KNOWN"
  assert profile.classify_module("totally-unlisted-pkg").name == "UNLISTED"
  assert profile.classify_module("fs").name == "UNLISTED"


# ---------------------------------------------------------------------------
# Extraction: functions, classes, arrow fns, globals
# ---------------------------------------------------------------------------


def test_extract_function_and_class_with_methods():
  result = _extract("""
export function format(value) {
  return String(value).trim();
}

class Widget extends Base {
  render() { return "<div/>"; }
  static create() { return new Widget(); }
}
""")
  by_name = {s.qualified_name: s for s in result.symbols}
  fn = by_name["index.format"]
  assert fn.kind == "function"
  assert fn.signature == "format(value)"
  assert fn.start_line == 2 and fn.end_line == 4
  widget = by_name["index.Widget"]
  assert widget.kind == "class"
  render = by_name["index.Widget.render"]
  assert render.kind == "method"
  assert render.parent_symbol_id == widget.symbol_id
  create = by_name["index.Widget.create"]
  assert create.kind == "method"


def test_extract_arrow_functions_and_globals():
  result = _extract("""
const clamp = (value, lo) => Math.min(value, lo);
const CONFIG = { debug: true };
async function load() {
  return CONFIG;
}
""")
  by_name = {s.qualified_name: s for s in result.symbols}
  clamp = by_name["index.clamp"]
  assert clamp.kind == "function"
  assert clamp.signature == "clamp(value, lo)"
  config = by_name["index.CONFIG"]
  assert config.kind == "global"


def test_extract_cjs_exports_and_require():
  result = _extract("""
const _ = require("underscore");
const helper = require("./helper.js");
module.exports = { run };

function run(x) {
  return helper(x) + _.first([1]);
}
""")
  imports = result.module_imports.imports["javascript"]
  assert "underscore" in imports
  assert "./helper.js" in imports
  # CJS export statement is header provenance, not an import.
  assert "module.exports" not in imports
  bindings = dict(b.split("=", 1) for b in result.module_imports.bindings)
  assert bindings["_"] == "underscore"
  assert bindings["helper"] == "./helper.js"
  run = next(s for s in result.symbols if s.qualified_name == "index.run")
  assert run.kind == "function"


def test_import_bindings_esm_forms():
  result = _extract("""
import { readFile } from "node:fs/promises";
import * as utils from "./utils.js";
import { helper as h } from "./helpers/format.js";
import lodash, { debounce as wait } from "lodash";
""")
  bindings = dict(b.split("=", 1) for b in result.module_imports.bindings)
  assert bindings["readFile"] == "node:fs/promises"
  assert bindings["utils"] == "./utils.js"
  # aliased named import binds the LOCAL name
  assert bindings["h"] == "./helpers/format.js"
  assert bindings["lodash"] == "lodash"
  assert bindings["wait"] == "lodash"


def test_jsx_and_cjs_parse_clean():
  source = """
import React from "react";

export const App = () => <div className="x"><Child a={1} /></div>;
"""
  result = _extract(source)
  app = next(s for s in result.symbols if s.qualified_name == "index.App")
  assert app.kind == "function"


# ---------------------------------------------------------------------------
# Calls
# ---------------------------------------------------------------------------


def test_call_classification_self_attribute_plain():
  result = _extract("""
function run(opts) {
  this.setup();
  this.config.apply(opts);
  lodash.map([1], (x) => x);
  helper();
}
""")
  run = next(s for s in result.symbols if s.qualified_name == "index.run")
  kinds = {(c.call_kind, c.callee_name, c.receiver) for c in run.calls}
  assert ("self", "setup", "this") in kinds
  assert ("attribute", "apply", "this.config") in kinds
  assert ("attribute", "map", "lodash") in kinds
  assert ("plain", "helper", "") in kinds


def test_dynamic_this_chains_captured():
  result = _extract("""
class Widget {
  render() {
    this.helper.render();
    this.paint();
  }
}
""")
  widget = next(s for s in result.symbols if s.qualified_name == "index.Widget")
  dynamics = {d.receiver_expr for d in widget.dynamic_calls}
  assert "this.helper" in dynamics


def test_nested_function_calls_belong_to_nested_symbol():
  result = _extract("""
function outer() {
  const inner = () => nestedCall();
  return inner;
}
""")
  by_name = {s.qualified_name: s for s in result.symbols}
  outer = by_name["index.outer"]
  assert not any(c.callee_name == "nestedCall" for c in outer.calls)


# ---------------------------------------------------------------------------
# Normalized hash (change detection)
# ---------------------------------------------------------------------------


def test_ast_hash_invariant_under_formatting():
  compact = "function f(a,b){return a+b;}"
  spaced = """
function f(a, b) {
  return a + b;  // comment
}
"""
  left = _extract(compact).symbols[0]
  right = _extract(spaced).symbols[0]
  assert left.ast_hash == right.ast_hash


def test_ast_hash_changes_on_token_edit():
  left = _extract("function f(a) { return a; }").symbols[0]
  right = _extract("function f(a) { return a + 1; }").symbols[0]
  assert left.ast_hash != right.ast_hash


# ---------------------------------------------------------------------------
# Leading comments
# ---------------------------------------------------------------------------


def test_leading_comments_attach_when_adjacent():
  result = _extract("""
/** Runs the thing. */
export function run() {
  return 1;
}
""")
  run = result.symbols[0]
  assert run.leading_comments == "Runs the thing."


def test_leading_comments_detached_when_blank_line_between():
  result = _extract("""
/** Not adjacent. */

export function run() {
  return 1;
}
""")
  run = result.symbols[0]
  assert run.leading_comments == ""


# ---------------------------------------------------------------------------
# Module naming hooks
# ---------------------------------------------------------------------------


def test_module_prefix_mints_path_names():
  adapter = rootless_adapter(JsAdapter)
  assert adapter.module_prefix("src/lib/util.js") == "lib/util"
  # A top-level index.js keeps its stem: an empty prefix is not a
  # stable symbol qualifier; nested index collapses to its directory.
  assert adapter.module_prefix("index.js") == "index"
  assert adapter.module_prefix("lib/index.js") == "lib"
  assert adapter.module_prefix("lib/util.js") == "lib/util"


def test_module_name_for_file_script_style():
  adapter = rootless_adapter(JsAdapter)
  assert adapter.module_name_for_file("lib/util.js") == "lib/util"


def test_local_module_names_offer_path_and_dir():
  adapter = rootless_adapter(JsAdapter)
  names = adapter.local_module_names("src/lib/util.js", "pkg")
  assert names == ("lib/util", "lib")


def test_js_module_name_strips_src_and_collapses_index():
  assert _js_module_name("src/lib/index.js") == "lib"
  assert _js_module_name("src/util.js") == "util"
  assert _js_module_name("lib/index.mjs") == "lib"
  assert _js_module_name("server.cjs") == "server"


# ---------------------------------------------------------------------------
# Specifier helpers (module-level, unit)
# ---------------------------------------------------------------------------


def test_root_of_spec_scope_spans_two_segments():
  assert _root_of_spec("lodash") == "lodash"
  assert _root_of_spec("lodash/debounce") == "lodash"
  assert _root_of_spec("@babel/core") == "@babel/core"
  assert _root_of_spec("@babel/core/lib") == "@babel/core"


def test_import_roots_reject_garbage():
  assert JsAdapter.import_roots("") == ()
  assert JsAdapter.import_roots("   ") == ()
  assert JsAdapter.import_roots(".") == ()
  assert JsAdapter.import_roots("#not-a-spec") == ()
  # An empty scoped name has no second segment to join.
  assert JsAdapter.import_roots("@") == ()


def test_read_package_json_and_workspaces(tmp_path):
  import json

  data = {
      "name": "demo",
      "workspaces": ["packages/*"],
  }
  with open(tmp_path / "package.json", "w") as handle:
    json.dump(data, handle)
  packages = tmp_path / "packages" / "alpha"
  packages.mkdir(parents=True)
  with open(packages / "package.json", "w") as handle:
    json.dump({"name": "@demo/alpha"}, handle)
  # A member dir with no manifest contributes nothing.
  (tmp_path / "packages" / "beta").mkdir()

  assert _read_package_json(str(tmp_path)) == data
  specs = _workspace_specs(str(tmp_path))
  assert specs == {"@demo/alpha": "packages/alpha"}


def test_read_package_json_tolerates_malformed(tmp_path):
  with open(tmp_path / "package.json", "w") as handle:
    handle.write("{not json")
  assert _read_package_json(str(tmp_path)) is None
  assert _read_package_json(str(tmp_path / "missing")) is None


def test_detect_import_roots_manifest_evidence(tmp_path):
  import json

  with open(tmp_path / "package.json", "w") as handle:
    json.dump({"name": "demo-js-app"}, handle)
  roots, evidence = JsAdapter.detect_import_roots(str(tmp_path))
  assert roots == ("demo-js-app",)
  assert evidence == "manifest"


def test_detect_import_roots_workspace_members(tmp_path):
  import json

  with open(tmp_path / "package.json", "w") as handle:
    json.dump({"name": "monolith", "workspaces": ["pkgs/*"]}, handle)
  for member in ("core", "utils"):
    member_dir = tmp_path / "pkgs" / member
    member_dir.mkdir(parents=True)
    with open(member_dir / "package.json", "w") as handle:
      json.dump({"name": f"@mono/{member}"}, handle)
  roots, evidence = JsAdapter.detect_import_roots(str(tmp_path))
  assert roots == ("monolith", "@mono/core", "@mono/utils")
  assert evidence == "manifest"


def test_detect_import_roots_layout_fallback(tmp_path):
  # No manifest: top-level non-denylist dirs anchor local naming.
  (tmp_path / "src").mkdir()
  (tmp_path / "lib").mkdir()
  (tmp_path / "node_modules").mkdir()
  (tmp_path / "dist").mkdir()
  roots, evidence = JsAdapter.detect_import_roots(str(tmp_path))
  assert roots == ("lib", "src")
  assert evidence == "derived"


def test_detect_import_roots_empty_tree(tmp_path):
  roots, evidence = JsAdapter.detect_import_roots(str(tmp_path))
  assert roots == ()
  assert evidence == "unknown"


# ---------------------------------------------------------------------------
# Interpretation (fetch snippet)
# ---------------------------------------------------------------------------


def test_interpretation_file_relative_import():
  record = {
      "coordinates": {
          "relative_path": "src/lib/util.js"
      },
      "qualified_name": "lib/util.format",
  }
  snippet = JsAdapter.interpretation(record, {})
  assert snippet == 'import { format } from "./lib/util.js"'


def test_interpretation_none_outside_roots():
  record = {"coordinates": {"relative_path": ""}, "qualified_name": "x"}
  assert JsAdapter.interpretation(record, {}) is None


# ---------------------------------------------------------------------------
# Session group contract
# ---------------------------------------------------------------------------


def test_session_import_groups_single_group():
  groups = JsAdapter.session_import_groups(["lodash", "./x.js"])
  assert groups == {"javascript": ["lodash", "./x.js"]}
