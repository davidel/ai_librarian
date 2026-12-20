"""JavaScript language package (ESM/CJS MVP).

See ``js_adapter`` for the adapter and ``register`` for the single
registration point. The grammar hooks mirror the Python adapter's
contracts with JS module semantics: `/`-separated module paths,
`@scope/pkg` roots that span two path segments, and Node's specifier
classes (relative / builtin / bare) mapped onto the shared verdict
ladder.
"""
