# llmodem — Architecture

> Technical documentation for the `~/quantenland.ai/llmodem` codebase.
> Written from source review. This is a living doc — update it whenever the
> code changes.

## 1. Overview

llmodem is a self-hosted **transparent OpenAI-compatible endpoint switch and
router**. It lets a user point any OpenAI-API client at a single local address
(`http://127.0.0.1:8000/v1`) while llmodem transparently routes each request to
the best available backend LLM endpoint.

It has two parallel planes:

- **Proxy plane** — a synchronous HTTPS-on-top of aiohttp server that accepts
  OpenAI-format requests, picks a backend endpoint, forwards, and rewrites the
  model name in both directions. This is the "data path".
- **Management plane** — a Textual TUI plus a background checker that probes
  endpoints for availability, model lists, capabilities and Prometheus metrics,
  and persists configuration to disk. This is the "control path".

The two planes share an in-memory `Registry` (config + live state) and a `Stats`
object (counters + access log). The TUI and proxy run in the **same process**.

## 2. Process model & threading

- Everything runs in a single Python process (entry point `llmodem.app:main`).
- The **Textual app** (`LlmodemApp`) owns the asyncio event loop.
- The **proxy** (`Proxy`) is an aiohttp `web.Application` started on the same
  loop.
- The **checker** (`Checker`) runs one asyncio *task* per enabled endpoint,
  launched via `asyncio.create_task`.
- The **Registry** guards its data structures with a `threading.RLock` (it can
  be touched from aiohttp handler threads as well as TUI actions), and `Stats`
  similarly protects its counters with an `RLock`.

There are no background OS thread pools of note; concurrency is asyncio
cooperative, with locks used defensively around shared mutable state.

## 3. Components

```
llmodem/
  app.py        Textual TUI + modal screens + app lifecycle
  proxy.py      aiohttp OpenAI-compatible proxy (routing, rewriting, fallback)
  checker.py    asyncio background health/model/metrics engine (one task/endpoint)
  endpoints.py  Endpoint + Registry (config, persistence, URL normalisation,
                capability heuristics)
  stats.py      AccessRecord / EndpointStats / Stats (counters + access log)
  metrics.py    Prometheus /metrics scraper + text parser
__main__.py     `python -m llmodem` -> app.main()
seed_config.py  one-shot config generator with known endpoints
run.sh          launcher for the venv
tests/          test_proxy.py, test_checker.py, test_app.py (headless)
```

Dependencies (from `pyproject.toml`): `textual>=0.86` (TUI), `aiohttp>=3.9`
(proxy), `httpx>=0.27` (checker/metrics HTTP). Python >= 3.11.

## 4. Data flow

### 4.1 Inbound request (data path)

```
OpenAI client
  -> POST http://127.0.0.1:8000/v1/chat/completions {model, messages, stream}
       -> Proxy._handle()
            - parses body (JSON or form/multipart)
            - reads requested_model + stream flag
       -> Proxy._resolve(requested_model)
            - 1. exact model available? -> highest-priority endpoint with it
            - 2. else fallback per policy (default endpoint + default model)
            - returns (endpoint, model_to_serve, note)
       -> Proxy._forward()
            - rewrites "model" in request body to serve_model
            - streams request to upstream endpoint
            - if streamed: relays SSE chunks; if not: returns full body
            - rewrites model name in response
            - records an AccessRecord into Stats
  <- response relayed back to client
```

### 4.2 Background check (control path)

```
Checker task (per enabled endpoint, every check_interval_s)
  -> GET {base}/models
       - on 200: mark online, latency, model list, capability guesses,
         and (optionally) scrape Prometheus /metrics
       - on failure: mark offline + last_error
  -> invoke on_update callback -> TUI refresh
```

### 4.3 Configuration persistence

`Registry.load()` / `Registry.save()` read and write `config.json`
(`~/quantenland.ai/llmodem/config.json`). Runtime probe results (`online`,
`latency`, `models`, `capabilities`, `metrics`) are **not** persisted — they are
recomputed on each startup.

## 5. Routing policy (`Proxy._resolve`)

Given a requested model:

1. **Exact match available** → route to the **highest-priority** endpoint that
   serves that model (from `Registry.find_endpoints_with_model`).
2. **Not available anywhere** → fall back to the **default endpoint**
   (`default_endpoint`) serving `default_model` (or its first discovered model,
   or the requested model itself if the endpoint has no discovered models yet).
   > Note: `fallback_policy` is **persisted but not consulted** by the router —
   > both `"highest"` and `"default"` currently produce identical behaviour.
3. **No endpoints configured** → `503 no_endpoint`.

Model names are rewritten in **both** the outgoing request and the response so
the client sees a stable, consistent model id.

## 6. Data model & persistence

`config.json` structure:

| field | type | purpose |
|---|---|---|
| `endpoints[]` | array | ordered list of endpoint configs (id, name, base_url, api_key, enabled, order, check_interval_s, scrape_metrics) |
| `default_endpoint_id` | str | which endpoint receives fallback traffic |
| `default_model` | str | model used for fallback |
| `fallback_policy` | "highest"\|"default" | fallback behaviour |
| `proxy.host` / `proxy.port` | str/int | local listener address |

Endpoint `order` is a derived field — `Registry.save()` re-normalises order
indices to `0..n-1` before writing, so order is always contiguous.

## 7. Security considerations

- Proxied traffic is **unencrypted** by default (`http://`). For LAN use this is
  fine; for anything crossing untrusted networks, terminate TLS in front or use
  `https://` endpoints and add TLS to the proxy itself (not currently
  implemented).
- API keys are stored **in plaintext** in `config.json`. The local listener
  (`0.0.0.0:8000` in the shipped config) is open on all interfaces — anyone on
  the network can reach the proxy and, in turn, the configured backends. No
  authentication is required of local clients.
- Only a fixed subset of upstream headers are forwarded (`content-type`,
  `accept`, `authorization`, and any `x-*` headers) — other headers are not
  passed through.
- The web listener binds `0.0.0.0` per the shipped `config.json`, while the
  documented default in code is `127.0.0.1`. Review which you actually want.

## 8. Known limitations

- Request/response streaming works, but token counting is heuristic (chunk
  snapping), not byte-exact.
- Capabilities (vision/embedding/image/audio) are **guessed from model names**,
  not confirmed — these can be wrong for exotic naming schemes.
- Prometheus scraping targets both `/metrics` and `${base_without_/v1}/metrics`;
  it is opportunistic and best-effort.
- `fallback_policy` is persisted but **not read** by the router — both values
  behave identically today (see §5).
- The proxy does not retry across endpoints if an upstream call fails mid-flight.
- Header forwarding is intentionally narrow, so some clients may lose
  custom headers.

## 9. Testing

Semantic, headless integration/smoke tests exist as standalone scripts (not a
pytest suite), each spinning up mock aiohttp upstreams:

- `test_proxy.py` — routing + rewriting + fallback against two mock servers.
- `test_checker.py` — probing + capability detection + metrics parsing.
- `test_app.py` — Textual Pilot-driven TUI smoke test.

See DEVELOPMENT.md for how to run them.
