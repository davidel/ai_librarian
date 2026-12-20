# demo-js-app

A minimal JavaScript package used as an end-to-end indexing fixture
(ESM only, no build step).

Modules:
- `index.js` — entry point: one bare npm import (`lodash`), one Node
  builtin (`node:fs`), two relative imports (`./lib/greet.js`,
  `./lib/stats.js`), one intra-module helper call (`normalizeName`)
- `src/lib/greet.js` — greeting formatting and label padding
- `src/lib/stats.js` — demo constants (population, growth, version)

The exercise covers the JS verdict ladder end to end: `lodash` is a
declared dependency whose root is in the curated KNOWN allowlist,
`node:fs` resolves as a builtin, and the relative specifiers resolve
file-relative through the gate's local ladder (INTERNAL). The anchor
edge is intra-module (`index.buildGreeting` → `index.normalizeName`)
because bare calls cross files only via the import gate — the same
graph contract every other fixture pins.
