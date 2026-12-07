"""C++ declaration attribution unit tests (public API only).

Covers the reverse include index contract and the aggregate_usage
declaration path: declared home wins over spelling, package-internal
declarations drop out of the surface, and the no-resolver callers keep
the exact spelling-only contract.
"""

from ai_librarian.indexer.include_index import build_reverse_index
from ai_librarian.indexer.usage import aggregate_usage
from ai_librarian.models import CallEdge, ExtractedSymbol, ModuleImports
from ai_librarian.parsing.proto import ResolveEvent


def _symbol(symbol_id, calls):
  return ExtractedSymbol(
      symbol_id=symbol_id,
      qualified_name=symbol_id,
      kind="function",
      signature="()",
      relative_path="src/pkg.cpp",
      start_line=1,
      end_line=2,
      ast_hash="h",
      calls=tuple(calls),
  )


def _result(calls, bindings=()):
  return type(
      "R", (), {
          "module_imports": ModuleImports.build(bindings=bindings),
          "symbols": [_symbol("pkg::caller", calls)],
      })()


def test_reverse_index_maps_resolved_targets_to_lane_roots():
  events = [
      ResolveEvent(spelling="<apifoo/aphostap>",
                   includer="src/pkg.cpp",
                   resolved_path="/usr/sysroot/apifoo/aphostap"),
      ResolveEvent(spelling="internal.h",
                   includer="src/pkg.cpp",
                   resolved_path="/pkg/internal.h"),
      ResolveEvent(spelling="<missing/h>", includer="src/pkg.cpp", resolved_path=None),
      ResolveEvent(spelling=None, includer="x", resolved_path="/tmp/y"),
  ]
  spelling_roots = {
      "<apifoo/aphostap>": "cpp:apifoo",
      "<missing/h>": "cpp:missing",
  }
  index = build_reverse_index(events, spelling_roots)
  # External spelling resolves under its lane root; internal and
  # unresolved spellings contribute nothing.
  assert index == {"/usr/sysroot/apifoo/aphostap": "cpp:apifoo"}


def test_reverse_index_first_classification_wins_on_collision():
  events = [
      ResolveEvent(spelling="<a/h>", includer="p.cpp", resolved_path="/usr/include/h"),
      ResolveEvent(spelling="<b/h>", includer="p.cpp", resolved_path="/usr/include/h"),
  ]
  index = build_reverse_index(events, {"<a/h>": "cpp:a", "<b/h>": "cpp:b"})
  assert index == {"/usr/include/h": "cpp:a"}


def test_declared_home_groups_under_lane_root_with_declared_path():
  edge = CallEdge(callee_name="greet",
                  call_kind="plain",
                  declared_path="Apfoo::greet",
                  declared_file="/usr/sysroot/apifoo/aphostap")
  usage = aggregate_usage({"src/pkg.cpp": _result([edge])},
                          declared_root_for_file=lambda path: "cpp:apifoo"
                          if path == "/usr/sysroot/apifoo/aphostap" else None)
  assert usage == {
      "cpp:apifoo": {
          "apis": ["Apfoo::greet"],
          "call_sites": 1,
          "symbols": ["pkg::caller"],
          "api_symbols": {
              "Apfoo::greet": ["pkg::caller"]
          },
      }
  }


def test_unindexed_declaration_drops_instead_of_spelling():
  # Package-internal declaration (resolver returns None): the call
  # leaves the usage surface — even with bindings absent (C++ shape).
  edge = CallEdge(callee_name="helper",
                  call_kind="plain",
                  declared_path="pkg::helper",
                  declared_file="/pkg/src/helper.h")
  usage = aggregate_usage({"src/pkg.cpp": _result([edge])},
                          declared_root_for_file=lambda path: None)
  assert usage == {}


def test_declared_edge_without_resolver_behaves_as_before():
  # Pure-Python callers (no declared_root_for_file) get the spelling
  # contract: a declared edge with no bindings attributes to nothing.
  edge = CallEdge(callee_name="greet",
                  call_kind="plain",
                  declared_path="Apfoo::greet",
                  declared_file="/usr/sysroot/apifoo/aphostap")
  usage = aggregate_usage({"src/pkg.cpp": _result([edge])})
  assert usage == {}


def test_python_spelling_contract_untouched():
  # The spelling branch keeps its exact pre-existing behavior for Python
  # callers: bindings resolve, roots group on the first dotted segment.
  edge = CallEdge(callee_name="read_csv", call_kind="attribute", receiver="pd")
  usage = aggregate_usage({"src/app.py": _result([edge], bindings=["pd=pandas"])})
  assert usage == {
      "pandas": {
          "apis": ["pandas.read_csv"],
          "call_sites": 1,
          "symbols": ["pkg::caller"],
          "api_symbols": {
              "pandas.read_csv": ["pkg::caller"]
          },
      }
  }
