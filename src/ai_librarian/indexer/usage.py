"""Usage-surface aggregation (6.5): attribute call sites to modules.

Phase-1 static analysis — a pure join of two parse-stage artifacts, no
LLM involved:

* per symbol: ``CallEdge`` evidence records (``receiver``,
  ``callee_name``, ``call_kind``) extracted from the symbol body;
* per file: ``ModuleImports.bindings`` — the binding map emitted by the
  adapters (``pd=pandas``, ``linalg=numpy.linalg``, plain ``numpy=numpy``).

Every call whose receiver (attribute calls) or bare callee name (plain
name calls) matches an import root becomes a usage record for that root.

Data flow:

  parse_stage artifacts -> CallEdge[symbol_id, receiver, callee_name, call_kind]
                          + ModuleImports{root: [binding_aliases]}
  -> group by root (first segment of dotted import)
  -> usage[root] = {apis: set, call_sites: int, symbols: set}
  -> persisted in pipeline stats as websearch lane input

Why no LLM: usage-surface is pure static analysis. The parse stage
already extracted all call sites and import bindings; joining them
is deterministic and needs no model call. This keeps websearch lane
decisions fast and reproducible.

Why attribute by root: the websearch lane only needs to know which
external packages are actually used (not just imported). A call site
to `pd.read_csv()` means pandas is *used*, not just imported — that's
the signal for "this package needs websearch for pandas API docs."

Why sets not lists: deduplicate APIs, call sites, and symbols so the
usage surface is compact and comparable across runs.
calls) matches a binding is attributed to the imported dotted path,
keeping three counters per module root: distinct qualified APIs, call
sites, and consumer symbols.

Attribution is deliberately conservative — evidence, not proof. Matches
must be exact, or a clean attribute-traversal prefix (longest prefix
wins, so two bindings never fight over one receiver). Everything else is
dropped, never guessed: dynamic dispatch, ``getattr``-built receivers,
and unimported names are invisible here by design. The summarize loop's
in-loop websearch (6.6) covers what this pass cannot attribute — missing
evidence must degrade to "unknown", not to a wrong verdict.
"""

_DOT = "."


def parse_bindings(binding_strings):
  """Parse ``name=dotted.path`` strings into a dict.

  Args:
    binding_strings: ``ModuleImports.bindings`` entries.

  Returns:
    dict[str, str]: in-file name -> dotted path it denotes.
  """
  bindings = {}
  for entry in binding_strings:
    name, _, path = entry.partition("=")
    if name and path:
      bindings[name] = path
  return bindings


def qualified_api(edge, bindings):
  """Qualified API string for one call edge, or None when unattributable.

  Args:
    edge: `CallEdge` evidence record (receiver / callee_name / call_kind).
    bindings: name -> dotted path map from `parse_bindings`.

  Returns:
    str | None: e.g. ``numpy.linalg.norm`` for ``np.linalg.norm(x)`` with
    binding ``np=numpy``; the plain dotted path itself for a from-imported
    callable (``from numpy import linalg`` + ``linalg(...)`` ->
    ``numpy.linalg``). ``call_kind == "self"`` edges are intra-class and
    always None.
  """
  if edge.call_kind == "self":
    return None
  if edge.call_kind == "plain":
    # ``from x import y`` + ``y(...)``: the callee name resolves directly.
    # Relative imports (``from .mod_a import helper``) bind to a
    # leading-dot path: intra-package wiring, never an external root.
    path = bindings.get(edge.callee_name)
    return None if path is None or path.startswith(_DOT) else path
  # Attribute call: the receiver must name a binding, either exactly or
  # as the longest attribute-traversal prefix (``np.linalg`` with
  # binding ``np=numpy`` attributes to ``numpy`` with suffix ``linalg``).
  if not edge.receiver:
    return None
  path = bindings.get(edge.receiver)
  suffix = ""
  if path is None:
    best_name = None
    for name in bindings:
      prefix = name + _DOT
      if edge.receiver.startswith(prefix):
        if best_name is None or len(name) > len(best_name):
          best_name = name
    if best_name is not None:
      path = bindings[best_name]
      suffix = edge.receiver[len(best_name) + len(_DOT):]
  # Relative-import bindings (``from .mod_a import helper`` binds
  # ``helper=.mod_a.helper``) resolve to a leading-dot path whose root
  # component is empty: intra-package wiring, never an external import
  # root — drop it like the gate's local-module classification does.
  if path is None or path.startswith(_DOT):
    return None
  parts = [path]
  if suffix:
    parts.append(suffix)
  parts.append(edge.callee_name)
  return _DOT.join(parts)


def aggregate_usage(parse_results):
  """Per-module-root usage surface across one parsed package.

  Args:
    parse_results: ``ParseResult`` mapping from the parse stage, keyed by
      package-relative file path.

  Returns:
    dict[str, dict]: first component of the attributed dotted path (the
    import root the gate classifies) -> ``{"apis": sorted list of
    qualified APIs, "call_sites": int, "symbols": sorted symbol ids}``.
    Roots with zero attributable calls are absent — absence is the
    signal, not an empty record.
  """
  usage = {}
  for result in parse_results.values():
    bindings = parse_bindings(result.module_imports.bindings)
    if not bindings:
      continue
    for symbol in result.symbols:
      for edge in symbol.calls or ():
        api = qualified_api(edge, bindings)
        if api is None:
          continue
        root = api.split(_DOT)[0]
        record = usage.setdefault(root, {
            "apis": set(),
            "call_sites": 0,
            "symbols": set(),
        })
        record["apis"].add(api)
        record["call_sites"] += 1
        record["symbols"].add(symbol.symbol_id)
  return {
      root: {
          "apis": sorted(record["apis"]),
          "call_sites": record["call_sites"],
          "symbols": sorted(record["symbols"]),
      } for root, record in usage.items()
  }
