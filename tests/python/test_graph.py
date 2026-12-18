"""Tests for SymbolGraph: static edges, Tarjan SCC, leveling, hashes.

The core invariant under test: *only statically resolvable calls become
edges*; unresolved evidence must never join two symbols (a false edge
would corrupt SCC collapse and dependency_tree_hash).

Python qualified names carry the dotted module prefix (``mod.fn``),
so all ids below look like ``::mod.Class.method``.
"""

import pytest

from ai_librarian.indexer.graph import SymbolGraph
from ai_librarian.parsing.python.python_adapter import PythonAdapter

from .conftest import parse_one, rootless_adapter


def _adapter():
  return rootless_adapter(PythonAdapter)


def _graph(source, path="mod.py"):
  adapter = _adapter()
  graph = SymbolGraph(adapters={"python": adapter})
  graph.add_symbols(parse_one(PythonAdapter, path, source, adapter=adapter).symbols)
  return graph


def test_static_self_call_resolves_to_sibling_method():
  graph = _graph("""
class A:
    def ping(self):
        return self.pong()

    def pong(self):
        return self.ping()
""")
  assert ("|mod.A.ping", "|mod.A.pong") in graph.edges()
  assert ("|mod.A.pong", "|mod.A.ping") in graph.edges()
  # No edges to/from the class symbol itself: containment is not
  # dependency (see SymbolGraph.containment_pairs).
  assert all(
      caller != "|mod.A" and callee != "|mod.A" for caller, callee in graph.edges())


def test_mutual_recursion_forms_single_scc():
  graph = _graph("""
def even():
    return odd()

def odd():
    return even()
""")
  sccs = graph.sccs()
  members = next(scc for scc in sccs if len(scc) == 2)
  assert set(members) == {"|mod.even", "|mod.odd"}
  # Both members share one level (SCC = one summarize-as-one unit).
  levels = graph.topological_levels()
  assert levels["|mod.even"] == levels["|mod.odd"]


def test_topological_levels_bottom_up():
  graph = _graph("""
def leaf():
    return 1

def mid():
    return leaf()

def top():
    return mid()
""")
  levels = graph.topological_levels()
  assert levels["|mod.leaf"] == 0
  assert levels["|mod.mid"] == 1
  assert levels["|mod.top"] == 2


def test_transitive_class_chain_levels():
  """Constructor-receiver resolution (Option A): ``A().go()`` — a method
  called on a freshly-constructed object — must produce the edge
  run -> A.go, so levels order helper < go < run."""
  graph = _graph("""
class A:
    def go(self):
        return self.helper()

    def helper(self):
        return 1

class B:
    def run(self):
        return A().go()
""")
  levels = graph.topological_levels()
  assert levels["|mod.A.helper"] == 0
  assert levels["|mod.A.go"] == 1
  assert levels["|mod.B.run"] == 2
  assert ("|mod.B.run", "|mod.A.go") in graph.edges()


def test_class_call_resolves_to_method():
  graph = _graph("""
class A:
    @staticmethod
    def s():
        return 1

def caller():
    return A.s()
""")
  assert ("|mod.caller", "|mod.A.s") in graph.edges()


def test_unresolved_receiver_stays_evidence_never_edge():
  graph = _graph("""
class A:
    def go(self):
        return self.strategy.execute()

def unrelated():
    return 1
""")
  edge_pairs = set(graph.edges())
  assert ("|mod.A.go", "|mod.unrelated") not in edge_pairs
  # The dynamic call is recorded on the symbol, untouched.
  go = graph.symbols["|mod.A.go"]
  assert [(d.receiver_expr, d.method_name) for d in go.dynamic_calls
         ] == [("self.strategy", "execute")]


def test_ambiguous_same_name_in_two_modules_does_not_resolve():
  """Same-named symbols from two modules: a bare ``helper()`` call is
  ambiguous *by qualified-name matching*, so it resolves to neither.
  This is the graph-level ambiguity contract (no guessing)."""
  adapter = _adapter()
  graph = SymbolGraph(adapters={"python": adapter})
  graph.add_symbols(
      parse_one(PythonAdapter, "mod_a.py", "def helper(x):\n    return 1\n").symbols)
  graph.add_symbols(
      parse_one(PythonAdapter, "mod_b.py", "def helper(x):\n    return 9\n").symbols)
  graph.add_symbols(
      parse_one(PythonAdapter, "mod_caller.py",
                "def caller():\n    return helper(1)\n").symbols)
  assert ("|mod_caller.caller", "|mod_a.helper") not in set(graph.edges())
  assert ("|mod_caller.caller", "|mod_b.helper") not in set(graph.edges())


def test_duplicate_symbol_id_guard_rejects_overload_collision():
  """Exact-qualified-name duplicates (C++ overload shape) raise: the
  graph contract refuses ambiguous node identity rather than guessing."""
  adapter = _adapter()
  graph = SymbolGraph(adapters={"python": adapter})
  graph.add_symbols(
      parse_one(PythonAdapter, "m.py", "def helper(x):\n    return 1\n").symbols)
  with pytest.raises(ValueError):
    graph.add_symbols(
        parse_one(PythonAdapter, "m.py", "def helper(x, y):\n    return 2\n").symbols)
  # Identical re-adds stay idempotent (Phase 3 re-indexing).
  graph.add_symbols(
      parse_one(PythonAdapter, "m.py", "def helper(x):\n    return 1\n").symbols)


def test_dependency_tree_hash_stable_and_sensitive():
  source = "def f(x):\n    return g(x)\n\ndef g(x):\n    return x\n"
  graph = _graph(source)
  base = graph.dependency_tree_hash()
  # Same graph rebuilt -> same hash (canonical ordering).
  assert _graph(source).dependency_tree_hash() == base
  # Formatting-only edit must not move the hash (static edges only).
  reformatted = "def f( x ):\n    return g( x )\n\ndef g(x):\n    return x\n"
  assert _graph(reformatted).dependency_tree_hash() == base
  # A token-level edit that changes call structure must move it.
  added = source.replace("def g(x):", "def h():\n    return g(1)\n\ndef g(x):", 1)
  assert _graph(added).dependency_tree_hash() != base


def test_cluster_hash_is_set_order_independent():
  graph = _graph("""
class A:
    def ping(self):
        return self.pong()

    def pong(self):
        return self.ping()
""")
  members = ["|mod.A.ping", "|mod.A.pong"]
  assert graph.cluster_hash(members) == graph.cluster_hash(reversed(members))
  # And it changes when a member's body changes.
  changed = _graph("""
class A:
    def ping(self):
        return self.pong()

    def pong(self):
        return 2 * self.ping()
""")
  assert graph.cluster_hash(members) != changed.cluster_hash(members)


def test_dynamic_calls_never_become_edges():
  graph = _graph("""
class Widget:
    def run(self):
        return self.handler.process()
""")
  assert set(graph.edges()) == set()


def test_containment_pairs_point_methods_at_their_class():
  graph = _graph("""
class A:
    def go(self):
        return 1
""")
  assert graph.containment_pairs() == [(":mod.A.go".replace(":", ":"), "|mod.A")] or (
      "|mod.A.go",
      "|mod.A",
  ) in graph.containment_pairs()
