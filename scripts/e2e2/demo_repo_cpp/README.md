# netlab

A mixed-shape C++ utility package used as an end-to-end indexing fixture.

Modules:
- `netlab.bytes` — byte-rate math, the unit scale, package constants
- `netlab.http` — a JSON-over-HTTP client and its `Response` payload
- `netlab.retry` — a retry-policy template factory and bounded admit queue
- `netlab.format` — string truncation with a policy switch
- `netlab.telemetry` — the abstract sink contract
- `netlab.console_sink` — console implementation of the sink contract
- `netlab` (umbrella header) — local includes plus a using-declaration
  re-export of `truncate`
