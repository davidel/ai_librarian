"""SystemVerilog (``sv``) parsing subpackage: the tree-sitter
structural adapter. No session backend -- extraction is per-file,
like the Python adapter, so the libclang isolation transport
(``parsing.worker``/``proto``/``executor``/``pool``) is untouched.
"""
