"""Java (``java``) parsing subpackage.

Extraction runs exclusively through the JDK Compiler Tree API session
in ``java_session`` (one whole-package semantic pass per batch,
dispatched by ``parsing.worker``'s ``backend="java"`` branch); there
is no per-file structural fallback. The JDK is touched only inside
the parse child (and its ``java`` grandchild) — the parent process
never loads anything Java.
"""
