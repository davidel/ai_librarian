"""SystemVerilog (``sv``) parsing subpackage.

Extraction runs through the isolated slang (pyslang) session in
``sv_session`` (one elaboration per package, dispatched by
``parsing.worker``'s ``backend="slang"`` branch); the tree-sitter
structural collector (``sv_collector``) remains as the syntax
fallback for files the session cannot cover. pyslang is imported
only inside the parse child — the parent process never loads it.
"""
