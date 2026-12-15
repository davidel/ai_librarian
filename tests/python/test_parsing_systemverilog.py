"""Tests for the SystemVerilog tree-sitter adapter (public interface).

Everything goes through ``extract_file`` and the adapter's public
hooks; no ``_``-prefixed internals are poked, per project test
policy. Covers the approved minimal kind mapping (module/interface/
package first-class; program/checker/config -> class; task ->
function/method by scope), instantiation/call classification, import
groups, and the normalized-hash invariants (format/comment edits are
invisible, token edits are not).
"""

import pytest

from ai_librarian.indexer.lanes import lane_language, lane_root
from ai_librarian.parsing.adapters import ensure_adapters_registered
from ai_librarian.parsing.base import adapter_for_language, get_adapter
from ai_librarian.parsing.sv.sv_adapter import SvAdapter

from .conftest import rootless_adapter


@pytest.fixture(scope="module", autouse=True)
def _registered():
  ensure_adapters_registered()


def _extract(source, path="rtl/top.sv"):
  return rootless_adapter(SvAdapter).extract_file(path, source)


def _by_name(result):
  return {symbol.qualified_name: symbol for symbol in result.symbols}


def test_registry_routes_sv_extensions():
  for path in ("top.sv", "rtl/defs.svh", "legacy.v", "legacy.vh"):
    assert get_adapter(path) is SvAdapter
  assert adapter_for_language("sv") is SvAdapter


def test_adapter_declares_slang_session_backend():
  assert SvAdapter.REQUIRES_SESSION_PARSE is True
  assert SvAdapter.SESSION_BACKEND == "pyslang"
  assert rootless_adapter(SvAdapter).resolve_backend(
      "top.sv", "module m; endmodule") == "tree_sitter"
  result = _extract("module m; endmodule\n")
  assert result.backend == "tree_sitter"


def test_extracts_module_interface_package():
  result = _extract("package pkg;\nendpackage\n"
                    "interface bus_if(input logic clk);\nendinterface\n"
                    "module leaf(input logic clk);\nendmodule\n")
  symbols = _by_name(result)
  assert symbols["pkg"].kind == "package"
  assert symbols["bus_if"].kind == "interface"
  assert symbols["leaf"].kind == "module"
  for symbol in symbols.values():
    assert symbol.parent_symbol_id is None
    assert symbol.relative_path == "rtl/top.sv"


def test_program_checker_config_map_to_class():
  result = _extract("program prog;\nendprogram\n"
                    "checker chk(input logic c);\nendchecker\n"
                    "config cfg;\n  design top;\nendconfig\n")
  symbols = _by_name(result)
  assert symbols["prog"].kind == "class"
  assert symbols["chk"].kind == "class"
  assert symbols["cfg"].kind == "class"


def test_functions_and_tasks_scoped_by_enclosing_declaration():
  result = _extract("package pkg;\n"
                    "  function automatic int add_one(int x);\n"
                    "    return x + 1;\n"
                    "  endfunction\n"
                    "endpackage\n"
                    "module top;\n"
                    "  task automatic tick();\n"
                    "  endtask\n"
                    "endmodule\n")
  symbols = _by_name(result)
  assert symbols["pkg::add_one"].kind == "function"
  assert symbols["pkg::add_one"].parent_symbol_id is None
  assert symbols["top::tick"].kind == "function"


def test_class_methods_carry_parent_and_method_kind():
  result = _extract("class drv;\n"
                    "  function new();\n"
                    "  endfunction\n"
                    "  task automatic run();\n"
                    "  endtask\n"
                    "endclass\n")
  symbols = _by_name(result)
  assert symbols["drv"].kind == "class"
  assert symbols["drv::new"].kind == "method"
  assert symbols["drv::new"].parent_symbol_id == "|drv"
  assert symbols["drv::run"].kind == "method"
  assert symbols["drv::run"].parent_symbol_id == "|drv"


def test_leading_comments_attach_to_declarations():
  result = _extract("// A leaf module.\n"
                    "module leaf;\n"
                    "endmodule\n"
                    "class drv;\n"
                    "  // Runs the driver.\n"
                    "  task run();\n"
                    "  endtask\n"
                    "endclass\n")
  symbols = _by_name(result)
  assert symbols["leaf"].leading_comments == "A leaf module."
  assert symbols["drv::run"].leading_comments == "Runs the driver."


def test_parameterized_module_and_class_names():
  result = _extract("module fifo #(parameter int DEPTH = 8) (input logic clk);\n"
                    "endmodule\n"
                    "class drv #(parameter int W = 8) extends base;\n"
                    "endclass\n")
  symbols = _by_name(result)
  assert "fifo" in symbols
  assert "drv" in symbols


def test_empty_source_raises_parse_error():
  from ai_librarian.parsing.base import ParseError

  with pytest.raises(ParseError):
    _extract("")


def test_include_and_package_imports_recorded():
  result = _extract('`include "common.svh"\n'
                    "module top;\n"
                    "  import my_pkg::*;\n"
                    "  import other_pkg::thing;\n"
                    "endmodule\n")
  imports = result.module_imports.to_dict()["imports"]
  assert imports["sv_include"] == ["common.svh"]
  assert set(imports["sv_import"]) == {"my_pkg::*", "other_pkg::thing"}
  assert '`include "common.svh"' in result.module_header.import_lines


def test_import_roots_and_builtins():
  assert SvAdapter.import_roots("my_pkg::*") == ("my_pkg",)
  assert SvAdapter.import_roots("other_pkg::thing") == ("other_pkg",)
  assert SvAdapter.import_roots("defs.svh") == ("defs.svh",)
  assert SvAdapter.is_builtin_import("std::*", ("std",))
  assert SvAdapter.is_builtin_import("uvm_pkg::*", ("uvm_pkg",))
  assert not SvAdapter.is_builtin_import("my_pkg::*", ("my_pkg",))


def test_resolve_file_relative_include_semantics():
  assert SvAdapter.resolve_file_relative("defs.svh", "rtl/top.sv") == "rtl/defs.svh"
  assert SvAdapter.resolve_file_relative("sub/defs.svh",
                                         "rtl/top.sv") == "rtl/sub/defs.svh"
  assert SvAdapter.resolve_file_relative("../shared/defs.svh",
                                         "rtl/top.sv") == "shared/defs.svh"
  # Escaping the workspace never resolves.
  assert SvAdapter.resolve_file_relative("../../etc/defs.svh", "rtl/top.sv") is None
  # Package spellings are not paths.
  assert SvAdapter.resolve_file_relative("pkg::*", "rtl/top.sv") is None


def test_instantiations_become_plain_edges_on_the_module():
  result = _extract("module leaf(input logic clk);\nendmodule\n"
                    "interface bus_if(input logic clk);\nendinterface\n"
                    "module top(input logic clk);\n"
                    "  leaf u_leaf(.clk(clk));\n"
                    "  bus_if #(.W(8)) u_bus(.clk(clk));\n"
                    "endmodule\n")
  top = _by_name(result)["top"]
  edges = {(edge.receiver, edge.callee_name, edge.call_kind) for edge in top.calls}
  assert ("u_leaf", "leaf", "plain") in edges
  assert ("u_bus", "bus_if", "plain") in edges


def test_subroutine_calls_classified_in_module_scope():
  result = _extract("module top;\n"
                    "  initial begin\n"
                    "    void'(pkg::add_one(2));\n"
                    "    u_leaf.helper();\n"
                    "    deep.a.b.c();\n"
                    "    $display(\"x\");\n"
                    "  end\n"
                    "endmodule\n")
  top = _by_name(result)["top"]
  by_callee = {edge.callee_name: edge for edge in top.calls}
  assert by_callee["add_one"].call_kind == "attribute"
  assert by_callee["add_one"].receiver == "pkg"
  assert by_callee["helper"].call_kind == "attribute"
  assert by_callee["helper"].receiver == "u_leaf"
  # System tasks have no symbol surface and are dropped.
  assert "$display" not in by_callee
  dynamics = {d.method_name: d for d in top.dynamic_calls}
  assert dynamics["c"].receiver_expr == "deep.a.b"


def test_subroutine_calls_classified_inside_tasks():
  result = _extract("class drv;\n"
                    "  task run();\n"
                    "    tick();\n"
                    "    this.finish();\n"
                    "  endtask\n"
                    "endclass\n")
  run = _by_name(result)["drv::run"]
  by_callee = {edge.callee_name: edge for edge in run.calls}
  assert by_callee["tick"].call_kind == "plain"
  assert by_callee["tick"].receiver == ""
  assert by_callee["finish"].call_kind == "attribute"
  assert by_callee["finish"].receiver == "this"


def test_lane_key_round_trips_through_decoder():
  key = SvAdapter.lane_key("my_pkg::thing")
  assert key == "sv:my_pkg"
  assert lane_language(key) == "sv"
  assert lane_root("my_pkg::*", "sv") == "sv:my_pkg"


def test_search_queries_are_systemverilog_flavored():
  assert SvAdapter.search_query("my_pkg") == ("my_pkg SystemVerilog library package")
  assert SvAdapter.search_api_query(
      "uvm", "run_phase") == ("SystemVerilog uvm run_phase reference documentation")


def test_interpretation_snippets_by_kind():
  module = SvAdapter.interpretation({"kind": "module", "qualified_name": "leaf"}, {})
  assert module["snippet"] == "leaf <instance> (...);"
  package = SvAdapter.interpretation({
      "kind": "package",
      "qualified_name": "my_pkg"
  }, {})
  assert package["snippet"] == "import my_pkg::*;"
  function = SvAdapter.interpretation({
      "kind": "function",
      "qualified_name": "pkg::f"
  }, {})
  assert function is None


def test_hash_ignores_formatting_and_comments():
  plain = _extract("module m;\nendmodule\n")
  decorated = _extract("// header comment\nmodule  m ; /* inline */\n"
                       "endmodule\n")
  assert plain.symbols[0].ast_hash == decorated.symbols[0].ast_hash


def test_hash_changes_on_token_edit_only_in_edited_subtree():
  before = _extract("module leaf;\n"
                    "  function automatic int helper();\n"
                    "    return 3;\n"
                    "  endfunction\n"
                    "endmodule\n"
                    "module other;\nendmodule\n")
  after = _extract("module leaf;\n"
                   "  function automatic int helper();\n"
                   "    return 4;\n"
                   "  endfunction\n"
                   "endmodule\n"
                   "module other;\nendmodule\n")
  hashes_before = {s.qualified_name: s.ast_hash for s in before.symbols}
  hashes_after = {s.qualified_name: s.ast_hash for s in after.symbols}
  assert hashes_before["leaf::helper"] != hashes_after["leaf::helper"]
  assert hashes_before["other"] == hashes_after["other"]


def test_str_and_bytes_content_agree():
  source = "module m;\nendmodule\n"
  from_str = _extract(source)
  from_bytes = _extract(source.encode("utf-8"))
  assert [s.qualified_name for s in from_str.symbols
         ] == [s.qualified_name for s in from_bytes.symbols]
  assert from_str.symbols[0].ast_hash == from_bytes.symbols[0].ast_hash


def test_malformed_source_degrades_without_crashing():
  result = _extract("module broken; logic [3:0] x = ;;; garbage\n")
  # ERROR nodes are skipped; whatever parsed cleanly still surfaces.
  assert isinstance(result.symbols, list)


# ------------------------------------------- extern/DPI/out-of-class --


def test_extern_prototypes_alone_are_bodyless_methods():
  result = _extract("class drv;\n"
                    "  extern function new(string name);\n"
                    "  extern virtual task run();\n"
                    "endclass\n")
  symbols = _by_name(result)
  assert symbols["drv::new"].kind == "method"
  assert symbols["drv::new"].has_body is False
  assert symbols["drv::new"].parent_symbol_id == "|drv"
  assert symbols["drv::run"].kind == "method"
  assert symbols["drv::run"].has_body is False


def test_out_of_class_definitions_qualify_and_link_to_class():
  result = _extract("class drv;\n"
                    "  extern function new(string name);\n"
                    "  extern virtual task run();\n"
                    "endclass\n"
                    "function drv::new(string name);\n"
                    "  super.new(name);\n"
                    "endfunction\n"
                    "task drv::run();\n"
                    "  tick();\n"
                    "endtask\n")
  symbols = _by_name(result)
  # Prototype + body collapse to one body-bearing symbol per name.
  qualified = [s.qualified_name for s in result.symbols]
  assert qualified.count("drv::new") == 1
  assert qualified.count("drv::run") == 1
  ctor = symbols["drv::new"]
  assert ctor.kind == "method"
  assert ctor.has_body is True
  assert ctor.parent_symbol_id == "|drv"
  # The grammar leaves `super.new(...)` as bare tokens in a
  # constructor body; the edge is still recorded.
  callees = {(e.receiver, e.callee_name) for e in ctor.calls}
  assert ("super", "new") in callees
  assert symbols["drv::run"].has_body is True
  assert symbols["drv::run"].calls[0].callee_name == "tick"


def test_dpi_import_declares_bodyless_symbol_export_does_not():
  result = _extract('package utils;\n'
                    '  import "DPI-C" function int c_helper(int x);\n'
                    '  import "DPI-C" context task t_helper();\n'
                    '  export "DPI-C" function sv_helper;\n'
                    "  function int sv_helper(int x);\n"
                    "    return x;\n"
                    "  endfunction\n"
                    "endpackage\n")
  symbols = _by_name(result)
  assert symbols["utils::c_helper"].kind == "function"
  assert symbols["utils::c_helper"].has_body is False
  assert symbols["utils::t_helper"].has_body is False
  # The export adds no twin: the definition is the only sv_helper.
  qualified = [s.qualified_name for s in result.symbols]
  assert qualified.count("utils::sv_helper") == 1
  assert symbols["utils::sv_helper"].has_body is True


def test_multi_instance_statement_emits_edge_per_instance():
  result = _extract("module leaf;\nendmodule\n"
                    "module top;\n"
                    "  leaf #(.W(8)) u_a (.clk(c)), u_b (.clk(c));\n"
                    "  leaf u_c (.clk(c));\n"
                    "endmodule\n")
  top = _by_name(result)["top"]
  receivers = {edge.receiver for edge in top.calls}
  assert receivers == {"u_a", "u_b", "u_c"}
  assert all(edge.callee_name == "leaf" for edge in top.calls)


def test_nonansi_module_header_extracts_module():
  result = _extract("module old_style(a, b, y);\n"
                    "  input a, b;\n"
                    "  output y;\n"
                    "  assign y = a & b;\n"
                    "endmodule\n")
  symbols = _by_name(result)
  assert symbols["old_style"].kind == "module"


def test_signature_keeps_full_multiline_header():
  source = ("module alu (\n"
            "    input logic clk,\n"
            "    input logic [7:0] rs,\n"
            "    output logic [7:0] out\n"
            ");\n"
            "endmodule\n")
  result = _extract(source)
  signature = _by_name(result)["alu"].signature
  assert signature.startswith("module alu (")
  assert "input logic clk" in signature
  assert "[7:0] rs" in signature
  assert "[7:0] out" in signature
  assert "\n" not in signature


def test_signature_caps_at_120_chars():
  ports = ", ".join(f"input logic p{i}" for i in range(30))
  source = f"module wide({ports});\nendmodule\n"
  result = _extract(source)
  signature = _by_name(result)["wide"].signature
  assert len(signature) == 120
  assert signature.endswith("...")


def test_typedef_callback_type_is_not_a_phantom_function():
  result = _extract("typedef function automatic int cb_t(int);\n"
                    "module m;\n"
                    "endmodule\n")
  symbols = _by_name(result)
  assert "cb_t" not in symbols
  assert symbols["m"].kind == "module"
