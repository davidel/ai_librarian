"""TypeScript's single registration point: adapter + language profile.

Imported by ``parsing.language_registry.ensure_registered``; importing
it runs the profile decorator and binds TS's plugin state process-wide.
The profile reuses the JavaScript ecosystem classification (shared
``js:`` lane and npm allowlist — decided slice-2 design D1): the lane
keys the *ecosystem*, not the grammar, and a `.ts` import of ``lodash``
is classified exactly like the same import from a `.js` file.

Adapter registration comes last so the profile (pure data, no parser
imports) binds first; the adapter import pulls in tree-sitter lazily
via its own module.
"""

from ai_librarian.parsing.language_registry import register_adapter, register_profile
from ai_librarian.parsing.js.register import JsProfile


@register_profile
class TsProfile(JsProfile):
  """TypeScript: JS ecosystem classification under the ``ts`` tag."""

  language = "ts"


# Adapter registration comes last (see module docstring).
from ai_librarian.parsing.ts.ts_adapter import TsAdapter  # noqa: E402

register_adapter(TsAdapter)
