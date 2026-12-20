"""TypeScript language package (`.ts`/`.tsx`/`.d.ts`/`.mts`/`.cts`).

Rides the JavaScript adapter's extraction machinery (same grammar
shapes for functions, classes, imports, and calls) and adds TS-only
declarations: interfaces, type aliases, enums (members as symbols,
mirroring C++'s enumerator treatment), abstract classes, namespaces
(``internal_module``), and ambient ``declare`` blocks. Declaration
sources (``.d.ts``) extract with ``has_body=False`` — the same slot
C++ header declarations use.

See ``ts_adapter`` for the adapter and ``register`` for the single
registration point. Imports resolve through the identical Node ladder
as JS, with a tsconfig ``paths``/``baseUrl`` alias rung as fallback.
"""
