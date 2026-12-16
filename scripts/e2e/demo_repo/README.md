# pkglab

A mixed-shape utility package used as an end-to-end indexing fixture.

Modules:
- `pkglab.constants` — tunable package-wide constants
- `pkglab.decorators` — retry and memoize decorators
- `pkglab.strings` — slugify, middle truncation, wrapping
- `pkglab.textcase` — label conversions via the `inflection` package
- `pkglab.validate` — value checks with a typed error
- `pkglab.stats` — mean, stddev, percentiles
- `pkglab.jsonl` — JSONL reading and writing
- `pkglab.net` — async fetch layer with a Protocol-typed retry policy
- `pkglab.task` — batch task dataclasses and lifecycle state machine
- `pkglab.batch` — bounded-concurrency async orchestration
- `pkglab.reporting` — nested package: tables and human units
- `pkglab.exporting` — re-export surface for the nested package
