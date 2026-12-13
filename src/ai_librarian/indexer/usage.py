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
  -> usage[root] = {apis: set, call_sites: int, symbols: set,
                    api_symbols: {api: set}}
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

Attribution is deliberately conservative — evidence, not proof. Matches
must be exact, or a clean attribute-traversal prefix (longest prefix
wins, so two bindings never fight over one receiver). Everything else is
dropped, never guessed: dynamic dispatch, ``getattr``-built receivers,
and unimported names are invisible here by design. The summarize loop's
in-loop websearch (6.6) covers what this pass cannot attribute — missing
evidence must degrade to "unknown", not to a wrong verdict.

C++ declaration evidence joins the same surface: a ``CallEdge``
carrying ``declared_path``/``declared_file`` attributes by the callee's
declared home — the lane root that owns the declaring header (reverse
include index) — instead of by call spelling, so a call spelled
``Eigen::Matrix`` groups under root ``cpp:eigen3`` with the API string
taken from the declared path (``Eigen::Matrix``), not from the call
spelling. A declaration no external include pulled in is
package-internal wiring and the call is dropped from the surface
rather than attributed to a wrong root. ``qualified_api`` stays a pure
spelling function: declaration evidence is resolved by
`aggregate_usage` before spelling attribution is ever consulted.
"""

from ai_librarian.models import SymbolMetadata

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
    always None. Declaration evidence never reaches here:
    `aggregate_usage` resolves it first.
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


def aggregate_usage(parse_results, declared_root_for_file=None, package_id=""):
  """Per-module-root usage surface across one parsed package.

  Args:
    parse_results: ``ParseResult`` mapping from the parse stage, keyed by
      package-relative file path.
    declared_root_for_file: optional callable (absolute declared-file
      realpath -> lane root or None) for C++ declaration
      evidence. Called once per distinct declared file; a resolved
      root groups that edge's APIs under the lane key with the declared
      path as the API string; None results leave those edges to
      spelling attribution or the drop below. Omitted by pure-Python
      callers — the surface is identical to the spelling-only contract.
    package_id: owning package, when known. Recorded symbol ids are
      rebound to `{package_id}|{qualified_name}` so they match the
      graph-stage ids the summarize stage intersects them with;
      empty (pure-Python/unit callers) keeps the adapter-prefilled
      ids as recorded.
   Returns:
     dict[str, dict]: import lane root -> ``{"apis": sorted list of
     qualified APIs, "call_sites": int, "symbols": sorted symbol ids,
    "api_symbols": {api: sorted symbol ids}}``. ``api_symbols``
    attributes each API to the symbols whose edges produced it — the
    per-API context filter the summarize stage needs (a symbol sees
    only the external APIs it actually touches). Roots with zero
    attributable calls are absent — absence is the signal, not an
    empty record.
  """
  usage = {}
  # Declared-file -> lane-root cache; the sentinel-free dict means a
  # resolved-None file never re-invokes the callable.
  declared_roots = {}
  for result in parse_results.values():
    bindings = parse_bindings(result.module_imports.bindings)
    for symbol in result.symbols:
      symbol_id = (SymbolMetadata.make_symbol_id(package_id, symbol.qualified_name)
                   if package_id else symbol.symbol_id)
      for edge in symbol.calls or ():
        if edge.declared_file is not None and declared_root_for_file is not None:
          if edge.declared_file not in declared_roots:
            declared_roots[edge.declared_file] = declared_root_for_file(
                edge.declared_file)
          root = declared_roots[edge.declared_file]
          if root is not None:
            # Declaration evidence is authoritative over the call's
            # spelling: the API string is the declared qualified path
            # (bindings and callee spelling are not consulted). The
            # symbol joins both the root surface and the API's own
            # attribution map.
            api = edge.declared_path or f"{root}::{edge.callee_name}"
            record = usage.setdefault(root, {
                "apis": set(),
                "call_sites": 0,
                "symbols": set(),
                "api_symbols": {},
            })
            record["apis"].add(api)
            record["api_symbols"].setdefault(api, set()).add(symbol_id)
            record["call_sites"] += 1
            record["symbols"].add(symbol_id)
            continue
        # No declaration root (unindexed header, dependent template, or
        # package-internal declaration): spelling attribution under the
        # file's binding map. Binding-less files drop here — a
        # spelling-only C++ edge contributes nothing to any root.
        if not bindings:
          continue
        api = qualified_api(edge, bindings)
        if api is None:
          continue
        root = api.split(_DOT)[0]
        record = usage.setdefault(root, {
            "apis": set(),
            "call_sites": 0,
            "symbols": set(),
            "api_symbols": {},
        })
        record["apis"].add(api)
        record["api_symbols"].setdefault(api, set()).add(symbol_id)
        record["call_sites"] += 1
        record["symbols"].add(symbol_id)
  return {
      root: {
          "apis": sorted(record["apis"]),
          "call_sites": record["call_sites"],
          "symbols": sorted(record["symbols"]),
          "api_symbols": {
              api: sorted(ids) for api, ids in record["api_symbols"].items()
          },
      } for root, record in usage.items()
  }
