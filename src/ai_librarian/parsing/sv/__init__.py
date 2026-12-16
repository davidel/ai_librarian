"""SystemVerilog (``sv``) parsing subpackage.

Extraction runs exclusively through the isolated slang (pyslang)
session in ``sv_session`` (one elaboration per package, dispatched
by ``parsing.worker``'s ``backend="slang"`` branch); there is no
per-file structural fallback. pyslang is imported only inside the
parse child — the parent process never loads it.
"""
