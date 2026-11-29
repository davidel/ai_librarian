"""Web knowledge for unresolvable EXTERNAL packages (Phase 6.2).

Public API: `WebSearch` (first-with-results backend chain), `fetch_url`
(SSRF-guarded HTML/PDF/text extraction), and the guard's error types.
The HTTP seam is injectable for network-free tests; production wires
`RequestsHttp` in the pipeline (Phase 6.4).
"""
