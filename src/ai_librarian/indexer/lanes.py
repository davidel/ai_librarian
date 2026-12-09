"""Lane routing: which unresolvable import root goes where.

The gate classifies every import root; the ones it cannot resolve
locally carry a *lane* that decides what the run does next (fail, or
describe the dependency from the web). Lane keys are language-tagged
so a single findings map can hold C++ and Python roots side by side.

These are pure functions over (raw import, language, config) with no
collaborators — the shared seam between the gate stage, the websearch
stage and the summarize stage, which all need the same routing
vocabulary.

Public surface:
  lane_root            — language-tagged lane key for a raw import
  lane_language        — inverse of lane_root
  lane_for_root        — lane for one unresolvable root
  websearch_policy     — resolved policy for the run
"""

from ai_librarian.parsing.base import adapter_for_language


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

  The only lane-key *decoder* in the codebase: matches the ``"cpp:"``
  lane-key prefix convention declared by the C++ adapter's
  ``lane_key`` hook. Adding a language with a distinct lane-key
  prefix means extending this one mapping — every lane consumer
  (search, web context) keeps asking this hook.
  """
  if root.startswith("cpp:"):
    return "cpp"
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
