"""C++ parsing subpackage: structural scan, libclang session backend,
and compile-flag machinery. Moved here verbatim from
``ai_librarian.parsing`` (Step 2 language isolation); filenames and
behavior are unchanged, only the import path gained a ``cpp.``
segment. ``parsing.worker`` (the spawn entry point) stays at the
``parsing`` root and imports its session backend from here.
"""
