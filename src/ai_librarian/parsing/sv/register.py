"""SystemVerilog's single registration point: adapter only.

Imported by ``parsing.language_registry.ensure_registered``. SV has no
curated known-module allowlist yet: its gate rungs treat ``std``/``uvm``
as builtin roots via ``SvAdapter.BUILTIN_ROOTS``, which is parsing
behavior, not curated ecosystem knowledge. A profile can be added here
later without touching shared code.
"""

from ai_librarian.parsing.language_registry import register_adapter
from ai_librarian.parsing.sv.sv_adapter import SvAdapter

register_adapter(SvAdapter)
