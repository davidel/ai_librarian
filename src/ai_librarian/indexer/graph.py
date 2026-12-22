"""Symbol dependency graph: static edges, SCC collapse, leveling.

This module turns per-symbol `CallEdge` evidence into the graph Phase 3
summarizes bottom-up:

* **Nodes:** ExtractedSymbol records (any kind).
* **Edges:** created *only* from statically resolvable evidence.
  Unresolved receivers stay evidence and never become edges — a false
  edge would join two unrelated summarize-as-one units and poison
  `dependency_tree_hash`.

Resolution rules (all conservative — ambiguous means "no edge"):

* ``self.method()`` → the method on the caller's enclosing class.
* ``Klass.method()`` where ``Klass`` names a local class/struct → the
  method under that class. A bare ``Klass()`` constructor call resolves
  to the class symbol itself.
* ``ns::fn()`` (C++) → ``ns.fn`` if that qualified name (or its
  class-member form) matches exactly one local symbol.
* bare ``helper()`` → the unique local symbol with that qualified name;
  C++ additionally tries the caller's namespace prefix and, for methods,
  the enclosing class scope (unqualified static calls).
* If two or more symbols share the candidate name, resolution is
  *skipped* (evidence only): picking one would be a guess, and a wrong
  edge is worse than a missing one (it corrupts SCC collapse).

Design notes:

* *Why Tarjan and not Kahn's algorithm?* Clusters are *SCCs*:
  mutually recursive symbols are summarized as one unit, and Kahn gives
  no SCCs. Tarjan yields both the SCCs and a valid topological order of
  the condensation in one pass.

* *Why iterative Tarjan (no recursion)?* Python's recursion limit is
  ~1000 frames; generated code nests deeper. The explicit frame stack
  with a successor iterator per frame reproduces the recursive
  algorithm's prologue (index/lowlink assignment at entry) and epilogue
  (fold child lowlink into parent at exit) exactly.

* *Why level 0 = no internal deps, not "leaf functions"?* A class whose
  methods call nothing is itself a valid level-0 cluster; "leaf" would
  bias the ordering toward functions and delay class summarization for
  no benefit.

* *Why is method→enclosing-class containment not in `edges()`?* It is
  containment, not dependency: the class doesn't *call* its methods.
  Phase 3 consumes `containment_pairs()` to order summarization (a class
  after its methods' cluster); `edges()` stays purely static call
  dependency so hashes remain honest.
"""

from ai_librarian.models import content_digest
from ai_librarian.parsing.language_registry import get_adapter

__all__ = ["SymbolGraph"]

_CLASS_KINDS = frozenset({"class", "struct"})


class SymbolGraph:
  """Static call graph over ExtractedSymbols with SCC + leveling.

  Attributes:
    symbols: dict symbol_id -> ExtractedSymbol. Insertion order is kept
      and used as the deterministic root order for traversal.
  """

  def __init__(self, adapters=None):
    #: Per-package adapter instances ({language: adapter}) naming
    #: this package's symbols; ``None`` (bare-graph contexts) falls
    #: back to rootless class-level naming, the pre-root-aware
    #: convention. Naming and resolution must consume the SAME
    #: instances, or module-scope call candidates drift from the
    #: qualified names the adapters minted.
    self._adapters = dict(adapters or {})
    self.symbols = {}
    # qualified_name -> [symbols] lookup built by add_symbols; see
    # _by_name.
    self._by_qualified_name = {}
    #: Memoized (sorted_edges, caller->callees adjacency), built lazily
    #: on the first `edges()`/`adjacency()` call and invalidated by
    #: `add_symbols`. Without it the summarize stage re-resolves every
    #: symbol's call evidence once per work item — O(items x edges),
    #: measured as ~46s of pure-Python CPU on the fmt corpus.
    self._edge_cache = None

  def add_symbols(self, extracted_symbols):
    """Register symbols (idempotent by symbol_id).

    Args:
      extracted_symbols: iterable of ExtractedSymbol.

    Raises:
      ValueError: If a duplicate symbol_id arrives with *different*
        content. Identical re-adds are allowed (Phase 3 re-indexing).
    """
    for symbol in extracted_symbols:
      existing = self.symbols.get(symbol.symbol_id)
      if existing is not None and existing != symbol:
        raise ValueError(
            f"Duplicate symbol_id with different content: {symbol.symbol_id}")
      self.symbols[symbol.symbol_id] = symbol
      # Index by qualified_name for _by_name: the resolver used to
      # linear-scan every symbol per call-edge candidate (O(N) per
      # lookup, ~6M lookups on the fmt corpus = ~78% of indexing time).
      bucket = self._by_qualified_name.setdefault(symbol.qualified_name, [])
      if existing is None:
        self._edge_cache = None
        bucket.append(symbol)

  def edges(self):
    """Return the list of ``(caller_id, callee_id)`` static call edges.

    Sorted for canonical hashing order (`dependency_tree_hash`); the
    sort is over tuples so unrelated insertion orders hash identically.
    """
    return list(self._edge_index()[0])

  def adjacency(self):
    """Caller symbol_id -> sorted callee symbol_ids (memoized dict).

    The per-item dependency lookup in the summarize stage consumes
    this instead of scanning all edges per item: O(members) per item
    rather than O(edges).
    """
    return self._edge_index()[1]

  def _edge_index(self):
    """Build (or return) the memoized edge list + adjacency map."""
    if self._edge_cache is None:
      adjacency = {}
      for symbol_id, symbol in self.symbols.items():
        for callee_id in self._resolve_calls(symbol):
          adjacency.setdefault(symbol_id, set()).add(callee_id)
      edges = sorted((caller, callee)
                     for caller, callees in adjacency.items()
                     for callee in callees)
      frozen = {caller: sorted(callees) for caller, callees in adjacency.items()}
      self._edge_cache = (edges, frozen)
    return self._edge_cache

  def _resolve_calls(self, symbol):
    """Resolve one symbol's call evidence to callee symbol_ids.

    Returns:
      list of resolved callee symbol_ids (deduplicated, no self-loops).
    """
    callees = []
    for edge in symbol.calls:
      resolved = self._resolve_one(symbol, edge)
      if resolved is not None and resolved != symbol.symbol_id:
        callees.append(resolved)
    # Preserve edge-set semantics: dedupe while keeping order stable.
    return list(dict.fromkeys(callees))

  def _resolve_one(self, symbol, edge):
    """Resolve a single CallEdge, or None when ambiguous/unresolvable."""
    if edge.call_kind == "self":
      parent = self.symbols.get(symbol.parent_symbol_id)
      if parent is None:
        return None
      return self._unique(self._member_id(parent.qualified_name, edge.callee_name))
    if edge.call_kind in ("class", "attribute"):
      receiver = edge.receiver or ""
      if "." in receiver:
        # ``pkg.mod_a.helper(y)``: a module-attribute call. The
        # receiver is a dotted module path bound intra-package (the
        # Phase 3 import gate verified it); the callee resolves under
        # the receiver-as-module prefix, with the package root name
        # kept as written.
        candidates = [
            f"{receiver}.{edge.callee_name}",
        ]
        hits = {c for c in candidates if self._by_name(c)}
        if len(hits) == 1:
          return self._by_name(hits.pop()).symbol_id
        return None
      # Option A (user-approved): a freshly-constructed receiver
      # ``X()`` is statically the class X — normalize the constructor
      # call away so ``X().method()`` resolves to the method.
      if receiver.endswith("()") and len(receiver) > 2:
        receiver = receiver[:-2]
      # The receiver may be written bare (``A``) while the class is
      # registered under its module-qualified name (``mod.A``): match
      # against symbols *by name* so module prefixes are handled
      # uniformly. Same ambiguity rule as everywhere else: the receiver
      # must name exactly one class-like symbol, else no edge.
      matches = [
          s for s in self.symbols.values() if s.kind in _CLASS_KINDS and
          (s.qualified_name == receiver or s.qualified_name.endswith("." + receiver))
      ]
      if len(matches) == 1:
        return self._unique(self._member_id(matches[0].qualified_name,
                                            edge.callee_name))
      return None
    if edge.call_kind == "namespace":
      # ``A::fn`` → candidate shapes, each must match exactly one local
      # symbol or the edge is dropped (evidence only):
      #   a) class-member: ``A.fn`` (static method called on the class)
      #   b) namespaced free function: ``A::fn`` as written
      #   c) both of the above prefixed with the caller's namespace —
      #     C++ name lookup is relative: ``Box::tag()`` written inside
      #     ``namespace geom`` refers to ``geom::Box::tag``.
      # NOTE: candidates are *qualified names* here (matched via
      # `_by_name`), unlike the self/class branches which match
      # symbol_ids directly — the two key spaces must not be mixed.
      if "::" in edge.callee_name:
        prefix, leaf = edge.callee_name.rsplit("::", 1)
        namespace = self._namespace_of(symbol.qualified_name)
        candidates = (
            f"{prefix}.{leaf}",  # a)
            edge.callee_name,  # b)
            f"{namespace}{prefix}.{leaf}",  # c) member
            f"{namespace}{edge.callee_name}",  # c) free function
        )
        hits = {c for c in candidates if self._by_name(c)}
        if len(hits) == 1:
          return self._by_name(hits.pop()).symbol_id
      return None
    if edge.call_kind == "plain" and "." in (edge.receiver or ""):
      # ``pkg.mod_a.helper(y)``: a module-attribute call. The receiver
      # is a dotted module path that the Phase 3 import gate bound to
      # this package; the callee lives under that module prefix.
      candidates = [
          edge.receiver + "." + edge.callee_name,
          # ``from pkg import mod_a`` + ``mod_a.f()`` — the receiver is
          # bound to an *object* of the module, so the callee resolves
          # under the *importing file's* module prefix too.
          (self._module_of(symbol) or "") and
          f"{self._module_of(symbol).rsplit('.', 1)[0]}.{edge.receiver}.{edge.callee_name}",
      ]
      hits = {c for c in candidates if c and self._by_name(c)}
      if len(hits) == 1:
        return self._by_name(hits.pop()).symbol_id
      return None
    # call_kind == "plain": bare name. Candidate *qualified names*, in
    # lexical-scope order:
    #   1. enclosing class scope (C++ unqualified member/static call)
    #   2. caller's namespace scope (C++ free function in same ns)
    #   3. caller's module scope (Python: the module of the *file*,
    #     via the language adapter's ``module_prefix`` hook — this is
    #     what makes ``return g(x)`` inside mod.py resolve to ``mod.g``;
    #     C++ adapters return the empty prefix and this candidate is
    #     skipped)
    #   4. global scope (Python top-level function in a bare file)
    #   5. the bare name as written (last resort; matches only when a
    #     symbol exists at exactly that qualified name)
    #   6. compiler-resolved suffixes (Java and other languages whose
    #     extractor hands back the fully qualified callee: strip the
    #     leading package segments — ``com.sq.Util.checkState`` matches
    #     ``Util.checkState``). Package-private spellings collide only
    #     when two same-named members exist; then the edge drops.
    # All candidates together must hit exactly one symbol or the edge
    # is dropped — Python name lookup crosses files only via imports,
    # which the Phase 3 gate resolves, so a bare call never
    # binds to another module's symbol here.
    candidates = []
    parent = self.symbols.get(symbol.parent_symbol_id)
    if parent is not None:
      candidates.append(f"{parent.qualified_name}.{edge.callee_name}")
    namespace = self._namespace_of(symbol.qualified_name)
    if namespace:
      candidates.append(f"{namespace}{edge.callee_name}")
    module = self._module_of(symbol)
    if module:
      candidates.append(f"{module}.{edge.callee_name}")
    candidates.append(edge.callee_name)
    parts = edge.callee_name.split(".")
    candidates.extend(".".join(parts[i:]) for i in range(1, len(parts)))
    hits = {c for c in candidates if self._by_name(c)}
    if len(hits) == 1:
      return self._by_name(hits.pop()).symbol_id
    return None

  def _module_of(self, symbol):
    """Dotted module prefix of the symbol's file, or None.

    Delegates to the file's language adapter ``module_prefix`` hook —
    the same convention the adapter used when *naming* these symbols,
    so call resolution and symbol naming cannot drift. Adapters whose
    qualified names carry no file-derived module component (C++) return
    the empty string, which this method surfaces as None: the plain-call
    candidate list then simply skips the module-scope candidate.
    """
    adapter_cls = get_adapter(symbol.relative_path)
    if adapter_cls is None:
      return None
    adapter = self._adapters.get(adapter_cls.LANGUAGE_NAME)
    if adapter is None:
      # No injected (path-bound) adapter for this symbol's language:
      # module naming is phrased against a package root, so there is
      # no honest rootless convention to fall back to — the graph
      # cannot guess a prefix, and call resolution simply skips the
      # module-scope candidate (same contract as the empty-string
      # adapter above).
      return None
    module = adapter.module_prefix(symbol.relative_path)
    return module or None

  def _member_id(self, class_qualified_name, method_name):
    """symbol_id of ``{Class}.{method}`` (adapters' member separator).

    Resolved through the qualified-name index so the returned id is
    the graph symbol's real (package-rebound) id; synthesizing one
    with an empty package prefix would never match a rebound graph.
    ``None`` when the member is unknown or ambiguous.
    """
    qualified_name = f"{class_qualified_name}.{method_name}"
    bucket = self._by_qualified_name.get(qualified_name, ())
    if len(bucket) == 1:
      return bucket[0].symbol_id
    return None

  def _by_name(self, qualified_name):
    """The single symbol with this qualified_name, or None if 0 or 2+."""
    bucket = self._by_qualified_name.get(qualified_name, ())
    return bucket[0] if len(bucket) == 1 else None

  def _unique(self, candidate_id):
    """Validate a resolved id exists; else None (no speculative edges)."""
    return candidate_id if candidate_id in self.symbols else None

  @staticmethod
  def _namespace_of(qualified_name):
    """Namespace prefix of a qualified name ("geometry::" from
    "geometry::Shape.count"); "" when the name has no ``::`` prefix
    outside the member separator (Python names never carry ``::``)."""
    # Strip the member segment first: ``geometry::Shape.count`` →
    # ``geometry::Shape`` → namespace ``geometry::``.
    owner = qualified_name.rsplit(".",
                                  1)[0] if "." in qualified_name else qualified_name
    if "::" in owner:
      return owner.rsplit("::", 1)[0] + "::"
    return ""

  def sccs(self):
    """Strongly connected components over static edges.

    Returns:
      list of SCCs (tuples of symbol_ids) in Tarjan emission order:
      reverse topological order of the condensation — every SCC is
      emitted *after* all SCCs it depends on. Phase 3 relies on this
      order to summarize dependencies before dependents.
    """
    return self._tarjan_scc()

  def _tarjan_scc(self):
    """Iterative Tarjan (module docstring explains why iterative).

    Each frame holds (node, successors-iterator). Entering a node
    assigns index/lowlink; popping a frame emits its SCC if it is a
    root and folds its lowlink into the parent — the exact prologue and
    epilogue of the recursive formulation.
    """
    adjacency = {}
    for caller, callee in self.edges():
      adjacency.setdefault(caller, []).append(callee)
    # Deterministic successor order: edges() is already sorted.
    index_of = {}
    lowlink = {}
    on_stack = set()
    tarjan_stack = []
    sccs = []
    counter = 0
    for root in self.symbols:
      if root in index_of:
        continue
      index_of[root] = lowlink[root] = counter
      counter += 1
      tarjan_stack.append(root)
      on_stack.add(root)
      call_stack = [(root, iter(adjacency.get(root, ())))]
      while call_stack:
        node, successors = call_stack[-1]
        child = next(successors, None)
        if child is None:
          # Frame complete: emit SCC if root of one, fold into parent.
          call_stack.pop()
          if lowlink[node] == index_of[node]:
            component = []
            while True:
              member = tarjan_stack.pop()
              on_stack.discard(member)
              component.append(member)
              if member == node:
                break
            sccs.append(tuple(component))
          if call_stack:
            parent = call_stack[-1][0]
            lowlink[parent] = min(lowlink[parent], lowlink[node])
        elif child not in index_of:
          # Tree edge: descend (assignment happens now — the recursive
          # form's first statement upon call).
          index_of[child] = lowlink[child] = counter
          counter += 1
          tarjan_stack.append(child)
          on_stack.add(child)
          call_stack.append((child, iter(adjacency.get(child, ()))))
        elif child in on_stack:
          # Back edge into the current SCC: relax lowlink.
          lowlink[node] = min(lowlink[node], index_of[child])
        # else: cross edge to a finished SCC — ignored by Tarjan.
    return sccs

  def topological_levels(self):
    """Level per symbol over the SCC condensation.

    Level 0 = no internal call dependencies; level n = 1 + max level of
    the SCCs it depends on. Computed by a single pass over `sccs()` in
    emission order: Tarjan emits dependencies first, so every SCC's
    dependencies are already leveled when it is processed (no work
    stack needed — that is the second payoff of choosing Tarjan).

    Returns:
      dict symbol_id -> int level (SCC members share a level).
    """
    sccs = self._tarjan_scc()
    scc_of = {}
    for scc in sccs:
      for member in scc:
        scc_of[member] = scc
    # deps[SCC] = set of distinct SCCs this SCC calls into.
    deps = {}
    for caller, callee in self.edges():
      caller_scc, callee_scc = scc_of[caller], scc_of[callee]
      if caller_scc != callee_scc:
        deps.setdefault(caller_scc, set()).add(callee_scc)
    level_of_scc = {}
    for scc in sccs:
      level_of_scc[scc] = 1 + max(
          (level_of_scc[d] for d in deps.get(scc, ())), default=-1)
    return {member: level_of_scc[scc_of[member]] for member in self.symbols}

  def cluster_hash(self, cluster):
    """Hash of one summarize-as-one unit.

    Args:
      cluster: iterable of symbol_ids in one SCC (or any member set the
        caller wants fingerprinted, e.g. class + its methods).

    Returns:
      str: sha256 over the members' ast_hashes, members sorted by
      symbol_id so the hash is set-order independent but stable for
      Phase 3's summary checkpointing. Empty input yields the digest of
      the empty sequence (never raises).
    """
    members = sorted(cluster)
    return content_digest([self.symbols[member].ast_hash for member in members])

  def dependency_tree_hash(self):
    """Hash over the canonical static edge set.

    Sorted edge tuples (see `edges`); unresolved evidence is excluded by
    construction, so reformatting or receiver-noise can never shift this
    hash — only *added/removed static edges* do, which is exactly the
    invalidation trigger.
    """
    return content_digest(sorted(self.edges()))

  def containment_pairs(self):
    """(method_id, class_id) pairs for Phase 3 summarization order.

    A class is summarized *after* its methods' cluster, so the
    indexer needs this ordering alongside `topological_levels`. Only
    pairs whose class symbol is present in the graph are returned —
    dangling parents (C++ out-of-line definitions whose header class was
    not indexed) are skipped: they cannot order anything.
    """
    return [(symbol_id, symbol.parent_symbol_id)
            for symbol_id, symbol in self.symbols.items()
            if symbol.kind == "method" and symbol.parent_symbol_id in self.symbols]
