"""Tests for the TypeScript tree-sitter adapter.

Everything runs offline: sources are strings fed straight to the
adapter, no LLM. Mirrors ``test_parsing_js.py`` conventions: the
path-bound adapter binds one shared empty temp root per module
(rootless naming convention), and the public batch ``parse`` is the
only driven surface.
"""

from ai_librarian.parsing.language_registry import ensure_registered
from ai_librarian.parsing.ts.ts_adapter import TsAdapter

from .conftest import parse_one, rootless_adapter

ensure_registered()


def _extract(source, rel="src/index.ts"):
  return parse_one(TsAdapter, rel, source, adapter=rootless_adapter(TsAdapter))


def _symbols(source, rel="src/index.ts"):
  return [s for s in _extract(source, rel).symbols if s.kind != "global"]


def _names(source, rel="src/index.ts"):
  return [s.qualified_name for s in _symbols(source, rel)]


def _globals(source, rel="src/index.ts"):
  return [s.qualified_name for s in _extract(source, rel).symbols if s.kind == "global"]


# ---------------------------------------------------------------------------
# Declarations


def test_interface_declaration_becomes_interface_symbol():
  assert _names("export interface Point { x: number; y: number }") == ["index.Point"]


def test_interface_symbol_kind():
  (symbol,) = _symbols("interface P { x: number }")
  assert symbol.kind == "interface"


def test_type_alias_becomes_global_symbol():
  source = "export type Alias = string | number;"
  assert _names(source) == []
  assert _globals(source) == ["index.Alias"]


def test_class_with_typed_members():
  source = """
export class Circle {
  radius: number;
  area(): number { return 0; }
}
"""
  assert _names(source) == ["index.Circle", "index.Circle.area"]


def test_abstract_class_is_class_kind():
  source = """
export abstract class Shape {
  abstract area(): number;
  describe(): string { return "s"; }
}
"""
  symbols = _symbols(source)
  shape = symbols[0]
  assert shape.qualified_name == "index.Shape"
  assert shape.kind == "class"
  assert [s.qualified_name for s in symbols[1:]
         ] == ["index.Shape.area", "index.Shape.describe"]


def test_enum_emits_enum_and_members():
  source = "export enum Color { Red, Green = 5, Blue }"
  extracted = _extract(source)
  names = [s.qualified_name for s in extracted.symbols]
  assert names == [
      "index.Color",
      "index.Color.Red",
      "index.Color.Green",
      "index.Color.Blue",
  ]
  assert extracted.symbols[0].kind == "global"


def test_namespace_emits_module_and_children():
  source = """
export namespace Inner {
  export function nested(): void {}
}
"""
  extracted = _extract(source)
  assert extracted.symbols[0].kind == "module"
  assert extracted.symbols[0].qualified_name == "index.Inner"
  assert "index.Inner.nested" in [s.qualified_name for s in extracted.symbols]


def test_ambient_module_declaration():
  source = '''
declare module "left-pad" {
  export function pad(s: string): string;
}
'''
  extracted = _extract(source)
  (module,) = [s for s in extracted.symbols if s.kind == "module"]
  assert module.qualified_name == "index.left-pad"


def test_declare_global():
  source = """
declare global {
  interface Window { sf: unknown }
}
"""
  extracted = _extract(source)
  (module,) = [s for s in extracted.symbols if s.kind == "module"]
  assert module.qualified_name == "index.global"


# ---------------------------------------------------------------------------
# Functions and arrow bindings (JS parity)


def test_function_declaration():
  assert _names("export function greet(name: string): string { return name; }") == [
      "index.greet"
  ]


def test_top_level_arrow_function():
  source = "export const arrow = (a: number): number => a * 2;"
  assert _names(source) == ["index.arrow"]


def test_top_level_const_value_is_global():
  assert _globals("export const limit = 10;") == ["index.limit"]


def test_calls_inside_function_are_recorded():
  source = """
function helper(): void {}
export function main(): void { helper(); }
"""
  main = [s for s in _extract(source).symbols if s.qualified_name == "index.main"][0]
  assert any(edge.callee_name == "helper" for edge in main.calls)


# ---------------------------------------------------------------------------
# Imports


def test_esm_import_roots():
  source = '''
import { readFile } from "node:fs/promises";
import * as path from "path";
import thing from "./lib/util";
import Default, { helper } from "./lib/other.js";
'''
  extracted = _extract(source)
  roots = extracted.module_imports.imports["javascript"]
  # Raw specifiers are kept verbatim (extensions included).
  assert roots == ("./lib/other.js", "./lib/util", "node:fs/promises", "path")


def test_import_type_counts_as_root():
  source = 'import type { Config } from "./config";'
  assert _extract(source).module_imports.imports["javascript"] == ("./config",)


def test_cjs_require():
  source = 'const util = require("./legacy");'
  assert _extract(source).module_imports.imports["javascript"] == ("./legacy",)


def test_import_bindings_record_aliases():
  source = 'import { helper as h } from "./lib/util";'
  bindings = _extract(source).module_imports.bindings
  assert "h=./lib/util" in bindings


# ---------------------------------------------------------------------------
# .d.ts declaration files


def test_dts_function_has_body_false():
  extracted = _extract("export function api(x: number): number;", rel="types/main.d.ts")
  (fn,) = [s for s in extracted.symbols if s.kind == "function"]
  assert fn.qualified_name == "types/main.api"
  assert fn.has_body is False


def test_dts_class_methods_have_body_false():
  source = """
export declare class Thing {
  size: number;
  render(): void;
}
"""
  extracted = _extract(source, rel="types/main.d.ts")
  render = [s for s in extracted.symbols if s.qualified_name.endswith("render")][0]
  assert render.has_body is False


def test_ts_implementation_has_body_true():
  extracted = _extract("export function api(x: number): number { return x; }")
  (fn,) = [s for s in extracted.symbols if s.kind == "function"]
  assert fn.has_body is True


def test_dts_interface_still_interface():
  extracted = _extract("export interface Opts { verbose?: boolean }",
                       rel="types/main.d.ts")
  (iface,) = [s for s in extracted.symbols]
  assert iface.kind == "interface"


# ---------------------------------------------------------------------------
# .tsx grammar


def test_tsx_parses_jsx_and_extracts_function():
  source = """
export function App(): JSX.Element {
  const onClick = (): void => { console.log("hi"); };
  return <button onClick={onClick}>go</button>;
}
"""
  extracted = _extract(source, rel="src/App.tsx")
  assert [s.qualified_name for s in extracted.symbols] == ["App.App"]


def test_tsx_import_roots():
  extracted = _extract('import React from "react";', rel="src/App.tsx")
  assert extracted.module_imports.imports["javascript"] == ("react",)


# ---------------------------------------------------------------------------
# Gate grammar: relative ladder and tsconfig aliases


def test_include_candidates_ts_ladder():
  adapter = rootless_adapter(TsAdapter)
  candidates = adapter.include_candidates("./util", "src/index.ts")
  assert "src/util" in candidates
  assert "src/util.ts" in candidates


def test_include_candidates_index_ts():
  adapter = rootless_adapter(TsAdapter)
  candidates = adapter.include_candidates("./lib", "src/index.ts")
  assert "src/lib/index.ts" in candidates


def test_include_candidates_dts():
  adapter = rootless_adapter(TsAdapter)
  candidates = adapter.include_candidates("./types", "src/index.ts")
  assert "src/types.d.ts" in candidates


def test_import_roots_relative_body():
  roots = TsAdapter.import_roots("./lib/util")
  assert roots == ("./lib/util",)


def test_import_roots_node_builtin():
  roots = TsAdapter.import_roots("node:fs/promises")
  assert roots == ("fs",)


def test_import_roots_bare_npm_root():
  roots = TsAdapter.import_roots("lodash/debounce")
  assert roots == ("lodash",)


def test_import_roots_scoped_root_spans_two_segments():
  roots = TsAdapter.import_roots("@babel/core/lib/x")
  assert roots == ("@babel/core",)


# ---------------------------------------------------------------------------
# Registry wiring


def test_ts_adapter_claimed_extensions():
  assert ".ts" in TsAdapter.EXTENSIONS
  assert ".tsx" in TsAdapter.EXTENSIONS
  assert ".mts" in TsAdapter.EXTENSIONS
  assert ".cts" in TsAdapter.EXTENSIONS


def test_ts_shares_javascript_import_group():
  assert TsAdapter.IMPORT_GROUPS == ("javascript",)


def test_ts_registers_in_registry():
  from ai_librarian.parsing.language_registry import (canonical_languages, get_adapter,
                                                      profile_for_language)

  assert "ts" in canonical_languages()
  assert canonical_languages().index("js") < canonical_languages().index("ts")
  assert canonical_languages().index("ts") < canonical_languages().index("cpp")
  assert get_adapter("src/main.ts") is TsAdapter
  assert get_adapter("src/main.tsx") is TsAdapter
  profile = profile_for_language("ts")
  assert profile.language == "ts"
