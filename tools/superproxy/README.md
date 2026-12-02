# superproxy

A small local proxy that injects API keys into requests to LLM and
search providers. Keys are read from the proxy's environment only;
clients call it without credentials and cannot see them.

The use case is running an indexer or any agent in a sandbox you don't
fully trust: the sandbox talks to the proxy, the proxy talks to
OpenRouter/OpenAI/Serper/Tavily/Brave/BrightData, and the keys never
appear in sandbox config or logs.

## Running

```Shell
OPENROUTER_API_KEY=... SERPER_API_KEY=... python3 -m superproxy
```

Binds to 127.0.0.1:9400 by default. `SUPERPROXY_BIND`,
`SUPERPROXY_PORT`, `SUPERPROXY_LOG_LEVEL` and `SUPERPROXY_LOG_FILE`
override that. `SUPERPROXY_CONNECT_TIMEOUT_S` and
`SUPERPROXY_READ_TIMEOUT_S` retune the per-handler upstream timeouts
(connect/pool and read/write) without code changes. A provider
without its key is disabled at startup with a warning and 404s when
called; the other handlers keep working.

## Routes

Requests look like `http://127.0.0.1:9400/<handler>/<path>?<query>`
and are forwarded to the handler's upstream with credentials attached:

- `openrouter`, `openai` -> `Authorization: Bearer`; paths
  `chat/completions`, `embeddings` (POST) and `models` (GET)
- `serper` -> `X-API-KEY`; path `search` (POST)
- `tavily` -> `api_key` field inside the JSON body; path `search` (POST)
- `brave` -> `X-Subscription-Token`; paths `res/search`, `res/suggest` (GET)

Anything else is a 404: unknown handler, wrong path, wrong method,
disabled handler - same answer for all of them, on purpose.
`GET /healthz` lists the enabled handlers.

## What it refuses to do

- It does not forward client headers. Only the injected credential and
  content headers go upstream.
- It does not follow redirects. A 3xx is relayed as-is, so the
  credential cannot be replayed against a different host.
- It does not log bodies. Handler, path, status, size, latency only.
- If a key shows up in an upstream response (error pages like to echo
  the request), the response is scrubbed before it is relayed.

## Tests

```Shell
pytest tools/superproxy/tests/
```

No network: the upstream is a mock transport that records what the
proxy actually sent.
