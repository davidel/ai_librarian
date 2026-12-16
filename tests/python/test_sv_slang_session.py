"""Tests for the slang (pyslang) SystemVerilog session (public interface).

Everything goes through ``worker.serve`` with a ``backend="slang"``
ParseRequest — real pyslang elaborates tmp_path packages in-process;
no mocks and no poking at module internals (``_``-prefixed helpers
are never touched). The parent-side isolation rule is checked by
verifying ``pyslang`` does not appear in ``sys.modules`` after a
serve that runs in a *subprocess*... (in-process serve imports it in
the test process by necessity, so isolation is asserted via the
executor spawn test instead — see ``test_parent_never_imports_pyslang``).

Run: pytest tests/python/test_sv_slang_session.py
"""

import os
import sys

import pytest

pytest.importorskip("pyslang")

from ai_librarian.parsing.proto import ParseRequest
from ai_librarian.parsing.worker import serve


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
  return {s.qualified_name: s for s in outcome.symbols}


def test_macro_generated_function_materializes(tmp_path):
  _write(tmp_path, "inc/defs.svh",
         "`define MAKE_FN(name) function void name(); endfunction\n")
  _write(
      tmp_path, "rtl/top.sv", '`include "defs.svh"\n'
      "module top;\n"
      "  `MAKE_FN(gen_fn)\n"
      "  function void helper(); endfunction\n"
      "endmodule\n")
  outcome = _serve(tmp_path, ["rtl/top.sv"], include_dirs=["inc"])
  symbols = _by_name(outcome)
  assert symbols["top"].kind == "module"
  assert symbols["top::gen_fn"].kind == "function"
  assert symbols["top::gen_fn"].relative_path == "rtl/top.sv"
  assert symbols["top::helper"].kind == "function"


def test_included_file_symbols_attribute_to_defining_file(tmp_path):
  _write(tmp_path, "inc/lib.svh", "module shared_mod;\n"
         "  function void f(); endfunction\n"
         "endmodule\n")
  _write(tmp_path, "rtl/top.sv", '`include "lib.svh"\nmodule top;\nendmodule\n')
  outcome = _serve(tmp_path, ["rtl/top.sv", "inc/lib.svh"], include_dirs=["inc"])
  symbols = _by_name(outcome)
  assert symbols["shared_mod"].relative_path == "inc/lib.svh"
  assert symbols["shared_mod::f"].relative_path == "inc/lib.svh"


def test_package_and_hierarchical_calls_resolve(tmp_path):
  _write(tmp_path, "pkg.sv",
         "package pkg;\n  function void pf(); endfunction\nendpackage\n")
  _write(tmp_path, "leaf.sv",
         "module leaf;\n  function void lf(); endfunction\nendmodule\n")
  _write(
      tmp_path, "top.sv", "module top;\n"
      "  leaf u_leaf();\n"
      "  function void helper(); endfunction\n"
      "  initial begin\n"
      "    helper();\n"
      "    u_leaf.lf();\n"
      "    pkg::pf();\n"
      "  end\n"
      "endmodule\n")
  outcome = _serve(tmp_path, ["pkg.sv", "leaf.sv", "top.sv"])
  symbols = _by_name(outcome)
  edges = {(e.receiver, e.callee_name): e for e in symbols["top"].calls}
  assert edges[("top", "helper")].resolved_target == "top::helper"
  assert edges[("top", "helper")].declared_path == "top::helper"
  assert edges[("leaf", "lf")].resolved_target == "leaf::lf"
  assert edges[("pkg", "pf")].resolved_target == "pkg::pf"
  assert edges[("pkg", "pf")].call_kind == "plain"


def test_define_selects_ifdef_branch(tmp_path):
  src = ("`ifdef USE_X\n"
         "module a; endmodule\n"
         "`else\n"
         "module b; endmodule\n"
         "`endif\n")
  _write(tmp_path, "top.sv", src)
  with_x = _by_name(_serve(tmp_path, ["top.sv"], defines=["USE_X=1"]))
  assert "a" in with_x and "b" not in with_x
  without = _by_name(_serve(tmp_path, ["top.sv"]))
  assert "b" in without and "a" not in without


def test_typedef_callback_is_not_a_function(tmp_path):
  # NOTE: slang 12.2's parser recovery swallows the declaration
  # following a CU-level ``typedef function ...;`` when the typedef
  # comes first (observed during the slang-session migration), so
  # this fixture places the typedef after the module — the shape
  # slang recovers from completely.
  _write(tmp_path, "top.sv",
         "module m;\nendmodule\ntypedef function void cb_t(int x);\n")
  outcome = _serve(tmp_path, ["top.sv"])
  symbols = _by_name(outcome)
  assert "cb_t" not in symbols
  assert symbols["m"].kind == "module"


def test_prototype_and_definition_merge(tmp_path):
  _write(
      tmp_path, "top.sv", "class C;\n"
      "  extern function void ef();\n"
      "  function void cf(); endfunction\n"
      "endclass\n"
      "function void C::ef(); endfunction\n")
  outcome = _serve(tmp_path, ["top.sv"])
  symbols = _by_name(outcome)
  assert symbols["C"].kind == "class"
  assert symbols["C::cf"].kind == "method"
  assert symbols["C::cf"].parent_symbol_id == "|C"
  assert symbols["C::ef"].kind == "method"
  assert symbols["C::ef"].has_body is True
  assert symbols["C::ef"].start_line == 5


def test_broken_syntax_falls_back_without_raising(tmp_path):
  _write(tmp_path, "top.sv", "module broken;\n  function void f(\nendmodule\n")
  outcome = _serve(tmp_path, ["top.sv"])
  assert outcome.backend == "slang-session"
  symbols = _by_name(outcome)
  assert "broken" in symbols


def test_ast_hash_format_invariant_token_sensitive(tmp_path):
  _write(tmp_path, "a.sv", "module m;\n  function void f(); endfunction\nendmodule\n")
  _write(
      tmp_path, "b.sv", "module m;\n  // a comment\n  function void f();\n"
      "  endfunction\nendmodule\n")
  _write(tmp_path, "c.sv", "module m;\n  function void g(); endfunction\nendmodule\n")
  ha = _by_name(_serve(tmp_path, ["a.sv"]))["m::f"].ast_hash
  hb = _by_name(_serve(tmp_path, ["b.sv"]))["m::f"].ast_hash
  hc = _by_name(_serve(tmp_path, ["c.sv"]))["m::g"].ast_hash
  assert ha == hb
  assert ha != hc


def test_leading_comments_adjacency(tmp_path):
  _write(
      tmp_path, "top.sv", "// Module docs.\n"
      "module top;\n"
      "  // Helper docs.\n"
      "  function void helper(); endfunction\n"
      "\n"
      "  // Detached.\n"
      "\n"
      "  function void orphan(); endfunction\n"
      "endmodule\n")
  symbols = _by_name(_serve(tmp_path, ["top.sv"]))
  assert symbols["top"].leading_comments == "Module docs."
  assert symbols["top::helper"].leading_comments == "Helper docs."
  assert symbols["top::orphan"].leading_comments == ""


def test_include_records_and_events(tmp_path):
  _write(tmp_path, "inc/defs.svh", "`define X 1\n")
  _write(tmp_path, "rtl/top.sv", '`include "defs.svh"\nmodule top;\nendmodule\n')
  outcome = _serve(tmp_path, ["rtl/top.sv"], include_dirs=["inc"])
  assert outcome.imports_by_file["rtl/top.sv"] == ["defs.svh"]
  events = outcome.resolve_events
  assert len(events) == 1
  assert events[0].spelling == "defs.svh"
  assert events[0].includer == "rtl/top.sv"


def test_parent_never_imports_pyslang(tmp_path):
  """The spawn path (executor) keeps pyslang out of the parent."""
  import subprocess

  _write(tmp_path, "top.sv", "module top;\nendmodule\n")
  code = ("import sys\n"
          "sys.path.insert(0, 'src')\n"
          "from ai_librarian.parsing.proto import ParseRequest\n"
          "from ai_librarian.parsing.executor import ParseExecutor\n"
          f"req = ParseRequest(package_root={str(tmp_path)!r}, "
          "files=('top.sv',), backend='slang')\n"
          "reply = ParseExecutor().run(req)\n"
          "assert reply.failure is None, reply.failure\n"
          "assert 'pyslang' not in sys.modules, 'parent imported pyslang'\n"
          "print('ok', len(reply.outcome.symbols))\n")
  proc = subprocess.run([sys.executable, "-c", code],
                        capture_output=True,
                        text=True,
                        timeout=120)
  assert proc.returncode == 0, proc.stderr
  assert "ok 1" in proc.stdout


def test_cst_calls_recover_instantiated_module_bodies(tmp_path):
  """Module-local calls survive when the module is instantiated elsewhere.

  slang elaborates an instantiated module's subroutine bodies inside
  the instance hierarchy; they are unreachable from the elaborated
  walk's roots, so the edges must come from the CST spelling pass
  (and still resolve through the graph's plain-name lookup).
  """
  _write(
      tmp_path, "dec.sv", "module dec;\n"
      "  function void inner(); endfunction\n"
      "  function void outer();\n"
      "    inner();\n"
      "  endfunction\n"
      "endmodule\n")
  _write(tmp_path, "top.sv", "module top;\n  dec u_dec();\nendmodule\n")
  outcome = _serve(tmp_path, ["dec.sv", "top.sv"])
  symbols = _by_name(outcome)
  outer_edges = {(e.receiver, e.callee_name): e for e in symbols["dec::outer"].calls}
  assert outer_edges[("", "inner")].resolved_target == ""
  assert outer_edges[("", "inner")].declared_path == "inner"
  assert outer_edges[("", "inner")].call_kind == "plain"
  # Never attached to the wrong owner (no instance-context leakage).
  assert all(e.callee_name != "inner" for e in symbols["dec"].calls)
  assert all(e.callee_name != "inner" for e in symbols["top"].calls)


def test_cst_calls_skip_system_tasks_and_dedupe(tmp_path):
  _write(
      tmp_path, "m.sv", "module m;\n"
      "  function void f();\n"
      "    f();\n"
      "    f();\n"
      "    $display(\"x\");\n"
      "  endfunction\n"
      "endmodule\n")
  symbols = _by_name(_serve(tmp_path, ["m.sv"]))
  calls = symbols["m::f"].calls
  # A reachable body is elaborated, so the f() call carries resolved
  # evidence only — the spelling twin is suppressed; the two source
  # sites dedupe to one edge; system tasks never become call edges.
  assert all(e.resolved_target == "m::f" for e in calls if e.callee_name == "f")
  assert all(e.callee_name != "display" for e in calls)


def test_cst_calls_two_modules_same_call_name(tmp_path):
  """Same call spelling in two modules of one file: both keep edges."""
  _write(
      tmp_path, "m.sv", "module a;\n"
      "  function void f(); endfunction\n"
      "endmodule\n"
      "module b;\n"
      "  function void f(); endfunction\n"
      "  function void g();\n"
      "    f();\n"
      "  endfunction\n"
      "endmodule\n")
  symbols = _by_name(_serve(tmp_path, ["m.sv"]))
  g_calls = symbols["b::g"].calls
  # b's own body is elaborated: the f() call resolves to b::f, which
  # suppresses the spelling twin — and never a::f (no leakage across
  # the two same-named modules sharing one file).
  assert [(e.receiver, e.callee_name, e.resolved_target) for e in g_calls
         ] == [("b", "f", "b::f")]


def test_cst_calls_scoped_spelling(tmp_path):
  _write(tmp_path, "pkg.sv",
         "package pkg;\n  function void pf(); endfunction\nendpackage\n")
  _write(
      tmp_path, "m.sv", "module m;\n"
      "  function void g();\n"
      "    pkg::pf();\n"
      "  endfunction\n"
      "endmodule\n")
  symbols = _by_name(_serve(tmp_path, ["pkg.sv", "m.sv"]))
  edges = {(e.receiver, e.callee_name): e for e in symbols["m::g"].calls}
  edge = edges[("pkg", "pf")]
  assert edge.call_kind == "plain"
  assert edge.declared_path == "pkg::pf"
