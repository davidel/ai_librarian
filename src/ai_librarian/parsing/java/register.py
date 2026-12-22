"""Java's single registration point: adapter + language profile.

Imported by ``parsing.language_registry.ensure_registered``; importing
it runs both registrations and binds Java's plugin state process-wide.

Java has no curated known-module allowlist yet: its gate rungs treat
JDK runtime roots (``java.*``/``javax.*``/``jdk.*``/``com.sun.*``) as
builtin via ``JavaAdapter.BUILTIN_ROOTS``, which is parsing behavior,
not curated ecosystem knowledge. A profile can be added here later
without touching shared code.
"""

from ai_librarian.parsing.language_registry import register_adapter
from ai_librarian.parsing.java.java_adapter import JavaAdapter

register_adapter(JavaAdapter)
