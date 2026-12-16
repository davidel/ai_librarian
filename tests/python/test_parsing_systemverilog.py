"""Tests for the SystemVerilog adapter (public interfaces).

Two surfaces, per the slang-session migration:

* Adapter hooks that never touched extraction (import roots,
  builtins, file-relative resolution, lane keys, interpretation) —
  exercised directly on ``SvAdapter``.
* Extraction behaviour — exercised through ``worker.serve`` with a
  ``backend="slang"`` ParseRequest (real pyslang elaborates tmp_path
  packages), mirroring ``test_sv_slang_session.py``. No
  ``_``-prefixed internals are poked, per project test policy.

Extraction through ``extract_file`` is gone: ``SvAdapter`` now
fails loudly there (tested), so no test may call it.
"""

import os

import pytest

pytest.importorskip("pyslang")

from ai_librarian.indexer.lanes import lane_language, lane_root
from ai_librarian.parsing.adapters import ensure_adapters_registered
from ai_librarian.parsing.base import adapter_for_language, get_adapter
from ai_librarian.parsing.proto import ParseRequest
from ai_librarian.parsing.sv.sv_adapter import SvAdapter
from ai_librarian.parsing.worker import serve

from .conftest import rootless_adapter


@pytest.fixture(scope="module", autouse=True)
def _registered():
  ensure_adapters_registered()


def _write(root, rel, text):
  full = os.path.join(str(root), *rel.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(text)


def _serve(root, files, defines=(), include_dirs=()):
  reply = serve(
      ParseRequest(
          package_root=str(root),
          files=tuple(files),
          backend="slang",
          defines=tuple(defines),
          sv_include_dirs=tuple(include_dirs),
      ))
  assert reply.failure is None, reply.failure
  return reply.outcome


def _by_name(outcome):
  return {symbol.qualified_name: symbol for symbol in outcome.symbols}


def _symbols(tmp_path, source, rel="rtl/top.sv"):
  _write(tmp_path, rel, source)
  return _by_name(_serve(tmp_path, [rel]))


# ---------------------------------------------------------- adapter hooks --


def test_registry_routes_sv_extensions():
  for path in ("top.sv", "rtl/defs.svh", "legacy.v", "legacy.vh"):
    assert get_adapter(path) is SvAdapter
  assert adapter_for_language("sv") is SvAdapter


def test_adapter_declares_slang_session_backend():
  assert SvAdapter.REQUIRES_SESSION_PARSE is True
  assert SvAdapter.SESSION_BACKEND == "pyslang"
  # resolve_backend reports the session, never tree-sitter.
  assert rootless_adapter(SvAdapter).resolve_backend(
      "top.sv", "module m; endmodule") == "slang-session"


def test_extract_file_fails_loudly():
  # Per-file structural extraction is removed; any generic path
  # reaching it is a routing bug and must surface, not silently
  # inherit the base-class stub.
  with pytest.raises(NotImplementedError):
    rootless_adapter(SvAdapter).extract_file("top.sv", "module m; endmodule\n")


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


# ------------------------------------------------------------- extraction --


def test_extracts_module_interface_package(tmp_path):
  symbols = _symbols(
      tmp_path, "package pkg;\nendpackage\n"
      "interface bus_if(input logic clk);\nendinterface\n"
      "module leaf(input logic clk);\nendmodule\n")
  assert symbols["pkg"].kind == "package"
  assert symbols["bus_if"].kind == "interface"
  assert symbols["leaf"].kind == "module"
  for symbol in symbols.values():
    assert symbol.parent_symbol_id is None
    assert symbol.relative_path == "rtl/top.sv"


def test_program_checker_config_map_to_class(tmp_path):
  symbols = _symbols(
      tmp_path, "program prog;\nendprogram\n"
      "checker chk(input logic c);\nendchecker\n"
      "config cfg;\n  design top;\nendconfig\n")
  assert symbols["prog"].kind == "class"
  assert symbols["chk"].kind == "class"
  assert symbols["cfg"].kind == "class"


def test_functions_and_tasks_scoped_by_enclosing_declaration(tmp_path):
  symbols = _symbols(
      tmp_path, "package pkg;\n"
      "  function automatic int add_one(int x);\n"
      "    return x + 1;\n"
      "  endfunction\n"
      "endpackage\n"
      "module top;\n"
      "  task automatic tick();\n"
      "  endtask\n"
      "endmodule\n")
  assert symbols["pkg::add_one"].kind == "function"
  assert symbols["pkg::add_one"].parent_symbol_id is None
  assert symbols["top::tick"].kind == "function"


def test_class_methods_carry_parent_and_method_kind(tmp_path):
  symbols = _symbols(
      tmp_path, "class drv;\n"
      "  function new();\n"
      "  endfunction\n"
      "  task automatic run();\n"
      "  endtask\n"
      "endclass\n")
  assert symbols["drv"].kind == "class"
  assert symbols["drv::new"].kind == "method"
  assert symbols["drv::new"].parent_symbol_id == "|drv"
  assert symbols["drv::run"].kind == "method"
  assert symbols["drv::run"].parent_symbol_id == "|drv"


def test_leading_comments_attach_to_declarations(tmp_path):
  symbols = _symbols(
      tmp_path, "// A leaf module.\n"
      "module leaf;\n"
      "endmodule\n"
      "class drv;\n"
      "  // Runs the driver.\n"
      "  task run();\n"
      "  endtask\n"
      "endclass\n")
  assert symbols["leaf"].leading_comments == "A leaf module."
  assert symbols["drv::run"].leading_comments == "Runs the driver."


def test_parameterized_module_and_class_names(tmp_path):
  symbols = _symbols(
      tmp_path, "module fifo #(parameter int DEPTH = 8) (input logic clk);\n"
      "endmodule\n"
      "class drv #(parameter int W = 8) extends base;\n"
      "endclass\n")
  assert "fifo" in symbols
  assert "drv" in symbols


def test_include_and_package_imports_recorded(tmp_path):
  _write(tmp_path, "inc/common.svh", "`define COMMON 1\n")
  _write(
      tmp_path, "rtl/top.sv", '`include "common.svh"\n'
      "module top;\n"
      "  import my_pkg::*;\n"
      "  import other_pkg::thing;\n"
      "endmodule\n")
  outcome = _serve(tmp_path, ["rtl/top.sv"], include_dirs=["inc"])
  imports = outcome.imports_by_file["rtl/top.sv"]
  assert "common.svh" in imports
  assert "my_pkg::*" in imports
  assert "other_pkg::thing" in imports


def test_instantiations_become_plain_edges_on_the_module(tmp_path):
  symbols = _symbols(
      tmp_path, "module leaf(input logic clk);\nendmodule\n"
      "interface bus_if(input logic clk);\nendinterface\n"
      "module top(input logic clk);\n"
      "  leaf u_leaf(.clk(clk));\n"
      "  bus_if #(.W(8)) u_bus(.clk(clk));\n"
      "endmodule\n")
  top = symbols["top"]
  edges = {(edge.receiver, edge.callee_name, edge.call_kind) for edge in top.calls}
  assert ("u_leaf", "leaf", "plain") in edges
  assert ("u_bus", "bus_if", "plain") in edges


def test_subroutine_calls_classified_in_module_scope(tmp_path):
  symbols = _symbols(
      tmp_path, "package pkg;\n"
      "  function automatic int add_one(int x);\n"
      "    return x + 1;\n"
      "  endfunction\n"
      "endpackage\n"
      "module leaf;\n"
      "  function void helper();\n"
      "  endfunction\n"
      "endmodule\n"
      "module top;\n"
      "  leaf u_leaf();\n"
      "  initial begin\n"
      "    void'(pkg::add_one(2));\n"
      "    u_leaf.helper();\n"
      "    $display(\"x\");\n"
      "  end\n"
      "endmodule\n")
  top = symbols["top"]
  by_callee = {edge.callee_name: edge for edge in top.calls}
  assert by_callee["add_one"].call_kind == "plain"
  assert by_callee["add_one"].receiver == "pkg"
  assert by_callee["add_one"].resolved_target == "pkg::add_one"
  assert by_callee["helper"].call_kind == "plain"
  assert by_callee["helper"].receiver == "leaf"
  assert by_callee["helper"].resolved_target == "leaf::helper"
  # System tasks have no symbol surface and are dropped.
  assert "$display" not in by_callee


def test_subroutine_calls_classified_inside_tasks(tmp_path):
  symbols = _symbols(
      tmp_path, "class drv;\n"
      "  task run();\n"
      "    tick();\n"
      "    this.finish();\n"
      "  endtask\n"
      "  function void tick();\n"
      "  endfunction\n"
      "  function void finish();\n"
      "  endfunction\n"
      "endclass\n")
  run = symbols["drv::run"]
  by_callee = {edge.callee_name: edge for edge in run.calls}
  assert by_callee["tick"].call_kind == "plain"
  assert by_callee["tick"].receiver == "drv"
  assert by_callee["tick"].resolved_target == "drv::tick"
  assert by_callee["finish"].call_kind == "plain"
  assert by_callee["finish"].receiver == "drv"
  assert by_callee["finish"].resolved_target == "drv::finish"


def test_hash_ignores_formatting_and_comments(tmp_path):
  plain = _symbols(tmp_path, "module m;\nendmodule\n", rel="a.sv")
  decorated = _symbols(tmp_path, "// header comment\nmodule  m ; /* inline */\n"
                       "endmodule\n",
                       rel="b.sv")
  assert plain["m"].ast_hash == decorated["m"].ast_hash


def test_hash_changes_on_token_edit_only_in_edited_subtree(tmp_path):
  before = _symbols(tmp_path, "module leaf;\n"
                    "  function automatic int helper();\n"
                    "    return 3;\n"
                    "  endfunction\n"
                    "endmodule\n"
                    "module other;\nendmodule\n",
                    rel="a.sv")
  after = _symbols(tmp_path, "module leaf;\n"
                   "  function automatic int helper();\n"
                   "    return 4;\n"
                   "  endfunction\n"
                   "endmodule\n"
                   "module other;\nendmodule\n",
                   rel="b.sv")
  assert before["leaf::helper"].ast_hash != after["leaf::helper"].ast_hash
  assert before["other"].ast_hash == after["other"].ast_hash


def test_malformed_source_degrades_without_crashing(tmp_path):
  _write(tmp_path, "rtl/top.sv", "module broken; logic [3:0] x = ;;; garbage\n")
  outcome = _serve(tmp_path, ["rtl/top.sv"])
  assert outcome.backend == "slang-session"
  assert isinstance(outcome.symbols, tuple)


# ------------------------------------------- extern/DPI/out-of-class --


def test_extern_prototypes_alone_are_bodyless_methods(tmp_path):
  symbols = _symbols(
      tmp_path, "class drv;\n"
      "  extern function new(string name);\n"
      "  extern virtual task run();\n"
      "endclass\n")
  assert symbols["drv::new"].kind == "method"
  assert symbols["drv::new"].has_body is False
  assert symbols["drv::new"].parent_symbol_id == "|drv"
  assert symbols["drv::run"].kind == "method"
  assert symbols["drv::run"].has_body is False


def test_out_of_class_definitions_qualify_and_link_to_class(tmp_path):
  symbols = _symbols(
      tmp_path, "class drv;\n"
      "  extern function new(string name);\n"
      "  extern virtual task run();\n"
      "  function void tick();\n"
      "  endfunction\n"
      "endclass\n"
      "function drv::new(string name);\n"
      "  super.new(name);\n"
      "endfunction\n"
      "task drv::run();\n"
      "  tick();\n"
      "endtask\n")
  ctor = symbols["drv::new"]
  assert ctor.kind == "method"
  assert ctor.has_body is True
  assert ctor.parent_symbol_id == "|drv"
  # ``super.new(...)`` with no base class elaborates to an unresolved
  # placeholder and is dropped (resolution-only edge rule).
  assert all(e.callee_name != "new" for e in ctor.calls)
  assert symbols["drv::run"].has_body is True
  assert symbols["drv::run"].calls[0].callee_name == "tick"
  assert symbols["drv::run"].calls[0].resolved_target == "drv::tick"


def test_dpi_import_declares_bodyless_symbol_export_does_not(tmp_path):
  _write(
      tmp_path, "rtl/top.sv", 'package utils;\n'
      '  import "DPI-C" function int c_helper(int x);\n'
      '  import "DPI-C" context task t_helper();\n'
      '  export "DPI-C" function sv_helper;\n'
      "  function int sv_helper(int x);\n"
      "    return x;\n"
      "  endfunction\n"
      "endpackage\n")
  outcome = _serve(tmp_path, ["rtl/top.sv"])
  symbols = _by_name(outcome)
  assert symbols["utils::c_helper"].kind == "function"
  assert symbols["utils::c_helper"].has_body is False
  assert symbols["utils::t_helper"].has_body is False
  # The export adds no twin: the definition is the only sv_helper.
  qualified = [s.qualified_name for s in outcome.symbols]
  assert qualified.count("utils::sv_helper") == 1
  assert symbols["utils::sv_helper"].has_body is True


def test_multi_instance_statement_emits_edge_per_instance(tmp_path):
  symbols = _symbols(
      tmp_path, "module leaf;\nendmodule\n"
      "module top;\n"
      "  leaf #(.W(8)) u_a (.clk(c)), u_b (.clk(c));\n"
      "  leaf u_c (.clk(c));\n"
      "endmodule\n")
  top = symbols["top"]
  receivers = {edge.receiver for edge in top.calls}
  assert receivers == {"u_a", "u_b", "u_c"}
  assert all(edge.callee_name == "leaf" for edge in top.calls)


def test_nonansi_module_header_extracts_module(tmp_path):
  symbols = _symbols(
      tmp_path, "module old_style(a, b, y);\n"
      "  input a, b;\n"
      "  output y;\n"
      "  assign y = a & b;\n"
      "endmodule\n")
  assert symbols["old_style"].kind == "module"


def test_signature_keeps_full_multiline_header(tmp_path):
  source = ("module alu (\n"
            "    input logic clk,\n"
            "    input logic [7:0] rs,\n"
            "    output logic [7:0] out\n"
            ");\n"
            "endmodule\n")
  symbols = _symbols(tmp_path, source)
  signature = symbols["alu"].signature
  assert signature.startswith("module alu (")
  assert "input logic clk" in signature
  assert "[7:0] rs" in signature
  assert "[7:0] out" in signature
  assert "\n" not in signature


def test_signature_caps_at_120_chars(tmp_path):
  ports = ", ".join(f"input logic p{i}" for i in range(30))
  source = f"module wide({ports});\nendmodule\n"
  symbols = _symbols(tmp_path, source)
  signature = symbols["wide"].signature
  assert len(signature) == 120
  assert signature.endswith("...")


def test_typedef_callback_type_is_not_a_phantom_function(tmp_path):
  symbols = _symbols(
      tmp_path, "module m;\nendmodule\n"
      "typedef function automatic int cb_t(int);\n")
  assert "cb_t" not in symbols
  assert symbols["m"].kind == "module"
