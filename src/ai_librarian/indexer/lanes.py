"""Lane routing: which unresolvable import root goes where.

The gate classifies every import root; the ones it cannot resolve
locally carry a *lane* that decides what the run does next (fail, or
describe the dependency from the web). Lane keys are language-tagged
so a single findings map can hold C++ and Python roots side by side.

These are pure functions over (raw import, language, config) with no
collaborators — the shared seam between the gate stage, the websearch
stage and the summarize stage, which all need the same routing
vocabulary.

Boundary rule (the reason `verdict_key`/`split_verdict_key` live
here): a bare raw import spelling (``dcpl/threadpool.h``,
``<vector>``, ``requests``) is vocabulary *inside* one language's
boundary — adapters produce it, `ImportGate.classify` consumes it
beside an explicit language argument. The moment a token is
*exported* to generic code (the gate mapping, the persisted
``pkg:<id>:imports`` record, every consumer of either), it carries
its language tag (``cpp:dcpl/threadpool.h``, ``python:requests``),
so one map can hold every language side by side without ambiguity.
This module owns that conversion in both directions; consumers
never re-derive it with ad-hoc splits.

Public surface:
  verdict_key          — exported (language-tagged) key for a raw import
  split_verdict_key    — inverse: (language, bare raw import)
  verdict_root         — (language, provider root) for an exported key
  lane_root            — language-tagged lane key for a raw import
  lane_language        — inverse of lane_root
  lane_for_root        — lane for one unresolvable root
  websearch_policy     — resolved policy for the run
"""

from ai_librarian.parsing.adapters import ensure_adapters_registered
from ai_librarian.parsing.base import adapter_for_language, languages

# Central registration bootstrap: importing the adapter modules
# performs their `register_adapter` side effect; `verdict_root`
# dispatches through the registry and stays empty without this
# (same pattern as pipeline.py).
ensure_adapters_registered()


def verdict_key(language, raw_import):
  """Exported verdict-mapping key: language tag + bare raw import.

  The single producer of the tagged form persisted in the gate
  mapping and the ``pkg:<id>:imports`` record. Inside a language
  boundary the raw spelling stays bare (adapters, `classify`); this
  is the crossing point where the tag is added.
  """
  return f"{language}:{raw_import}"


def split_verdict_key(key):
  """Inverse of `verdict_key`: (language, bare raw import).

  Generic consumers of the exported mapping/record call this instead
  of re-deriving the tag. A key without a tag (defensive; exported
  keys always carry one) splits as ``("", key)``.
  """
  language, sep, raw = (key or "").partition(":")
  if not sep:
    return "", key or ""
  return language, raw


def verdict_root(key):
  """(language, root) for one exported verdict key.

  Root extraction is language grammar, so it dispatches through the
  language adapter's ``import_roots``; the first candidate is the
  anchoring package name (``cpp:dcpl/threadpool.h`` -> ``dcpl``,
  ``cpp:<fmt/format.h>`` -> ``fmt``, ``python:requests.api`` ->
  ``requests``). Unknown language or no candidates degrade to an
  empty root — generic consumers skip the verdict rather than
  guessing a name.
  """
  language, bare_raw = split_verdict_key(key)
  adapter_cls = adapter_for_language(language)
  if adapter_cls is None:
    return language, ""
  candidates = adapter_cls.import_roots(bare_raw)
  return language, candidates[0] if candidates else ""


def lane_root(raw_import, language):
  """Language-tagged lane key for one unresolvable raw import.

  Delegates to the language's ``lane_key`` hook (bare dotted root for
  Python, ``"cpp:"``-prefixed include root for C++); never empty for
  an unresolvable import: single-segment bracket includes carry no
  resolution anchor, so the gate cannot mark them
  EXTERNAL_UNRESOLVABLE in the first place.
  """
  adapter = adapter_for_language(language)
  return adapter.lane_key(raw_import)


def lane_language(root):
  """Inverse of `lane_root`: the language tag encoded in a lane key.

  The only lane-key *decoder* in the codebase. Asks every registered
  adapter whether it owns ``root``'s lane-key prefix — the prefix
  convention lives on each adapter's ``lane_key`` hook (``"cpp:"``,
  ``"sv:"``, …), so adding a language needs no change here. Keys no
  registered adapter claims are the default bare-root convention
  (Python's dotted name).
  """
  ensure_adapters_registered()
  for language in languages():
    adapter_cls = adapter_for_language(language)
    if adapter_cls is not None and adapter_cls.owns_lane_key(root):
      return language
  return "python"


def lane_for_root(websearch_config, root):
  """Websearch lane for one unresolvable import root.

  Every unresolvable root goes to the websearch lane; the per-API
  loop caps the searched APIs per root (``max_unknown_apis`` ∩
  ``max_searches_per_root``), so heavy roots get their top-N APIs
  described per-API instead of being queued for a full reindex
  (which would misdescribe a whole-package dependency and could not
  even see the APIs). Light usage needs no lane distinction at all.
  """
  del root  # symmetric signature with lane_root; config decides alone
  if websearch_config is None:
    return "fail"
  return "websearch"


def websearch_policy(websearch_config):
  """Resolved policy for this run: config value, defaulting to never."""
  if websearch_config is None:
    return "never"
  return websearch_config["policy"]
