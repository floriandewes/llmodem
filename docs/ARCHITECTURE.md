# llmodem — Architecture

> Technical documentation for the `llmodem-dev` codebase (runtime config
> still defaults to `~/quantenland.ai/llmodem/config.json`). Written from
> source. This is a living doc — update it whenever the code changes.

llmodem is an **experimental** OpenAI-compatible switcher for a fleet of
often-changing vLLM endpoints, not a production gateway. Falling back to the
default model (then the next reachable model in the user's order) is
intentional.

## 1. Overview

A self-hosted **transparent OpenAI-compatible endpoint switch and router**.
Point any OpenAI-API client at a single local address
(`http://127.0.0.1:8000/v1`); llmodem routes each request to an online
backend that can serve the model.

Two planes in **one process**:

- **Proxy plane** — an aiohttp server on a **dedicated thread and event
  loop**. Accepts OpenAI-format requests, picks a backend, rewrites the
  request `model` to what will actually be served, forwards, and records
  stats. This is the data path.
- **Management plane** — a Textual TUI plus a background checker on the
  **TUI asyncio loop**. Probes availability, model lists, capabilities and
  Prometheus metrics, and persists configuration. This is the control path.

They share an in-memory `Registry` (config + live state) and a `Stats`
object (counters + access log), both guarded with `threading.RLock`.

## 2. Process model & threading

- Single Python process (entry point `llmodem.app:main`).
- The **Textual app** (`LlmodemApp`) owns asyncio loop A. The **checker**
  runs one task per enabled endpoint on that loop (`asyncio.create_task`).
  Manual `r` probes also run there.
- The **proxy** (`Proxy.start`) starts a daemon thread named `llmodem-proxy`
  with its **own** event loop. The aiohttp `AppRunner` / `TCPSite` and the
  long-lived `ClientSession` live on that loop so TUI rendering and checker
  HTTP cannot stall in-flight SSE relays.
- `Proxy.stop()` asks that loop to stop, joins the thread (10s), and the
  thread tears down the runner and session on the way out.
- `Registry` and `Stats` use `threading.RLock` because the proxy thread and
  the TUI loop both read/write them.

## 3. Components

```
llmodem-dev/
  llmodem/
    app.py        Textual TUI + modal screens + app lifecycle
    proxy.py      aiohttp OpenAI-compatible proxy (own thread + loop)
    checker.py    health/model/metrics engine (one task/endpoint, TUI loop)
    endpoints.py  Endpoint + Registry (config, URL normalisation, heuristics)
    stats.py      AccessRecord / EndpointStats / Stats
    metrics.py    Prometheus /metrics scraper + text parser
  __main__.py     python -m llmodem -> app.main()
  seed_config.py  one-shot config generator
  smoke.py        optional headless routing/reorder smoke
  run.sh          venv launcher
  tests/          pytest suite (ephemeral ports)
```

Dependencies (`pyproject.toml`): `textual>=0.86`, `aiohttp>=3.9`,
`httpx>=0.27`. Python >= 3.11. Tests additionally need `pytest` (and
`pytest-xdist` for `-n`).

## 4. Data flow

### 4.1 Inbound request (data path)

```
OpenAI client
  -> POST http://127.0.0.1:8000/v1/chat/completions  (proxy thread)
       -> Proxy._handle()
            parse body (JSON or form/multipart); read model + stream
       -> Proxy._resolve(requested_model)
            "default" alias -> configured default_model
            else online hosts for that model, load-sorted
            else unavailable_model_policy (fallback chain or 404)
       -> Proxy._run()
            rewrite request body.model to serve_model
            try up to two online hosts for that model
            on 5xx / timeout / empty stream before first byte: next host,
            then walk the fallback chain (exclude models already tried)
            relay the upstream response as-is (no response-body rewrite)
            record AccessRecord (requested vs served, note, prompt, reply)
  <- response to client
```

### 4.2 Background check (control path, TUI loop)

```
Checker task (per enabled endpoint, every check_interval_s)
  -> GET {base}/models  (shared httpx.AsyncClient)
       on 200: online, latency, model list, capability guesses,
               optional Prometheus scrape + tokens/s rate (delta)
       on failure: offline + last_error  (last model list is kept)
  -> on_update callback -> TUI refresh
```

`r` in the TUI runs `_check` immediately on every enabled endpoint; it does
not only reconcile tasks. The same immediate probe is triggered for the
affected endpoint(s) when one is **added** or **edited** (`_probe_endpoints`),
so a new/re-pointed host is never left showing "checking…" while it waits for
its background task to be scheduled.

A per-endpoint loop sleeps the full `check_interval_s` after a **healthy**
probe, but retries a **degraded** endpoint (down / probe failed) on a short
backoff (`down_retry_s`, default 5s) instead — so a host that briefly fails
self-recovers to UP as soon as it is reachable again, without a manual `r`.

### 4.3 Configuration persistence

`Registry.load()` / `Registry.save()` read and write `config.json`
(`$LLMODEM_DIR` or `~/quantenland.ai/llmodem/config.json`). `save()` writes
`*.tmp` then `os.replace`, then `chmod 600`. Runtime probe results
(`online`, `latency`, `models`, `capabilities`, `metrics`) are **not**
persisted.

## 5. Routing

Given a requested model:

1. Literal `"default"` resolves to `default_model`, then the same rules as
   any other id.
2. **Eligible set** = enabled + `online is True` + advertised the model.
   Down / still-checking endpoints never receive traffic.
3. **Load-aware pick** (direct match only) — sort by
   `(queue, running, endpoint order)`. Missing load sorts last (`+inf`).
4. **Mid-flight failover** — up to `_MAX_ATTEMPTS` (2) hosts for that
   model. 5xx, timeout, transport error, or an SSE stream that dies
   *before* the first byte → try the next host. 4xx is relayed, not
   retried. After the first SSE byte is written to the client, the stream
   is committed (synthetic `[DONE]` if the upstream cut off).
5. **Unavailable** — unadvertised, every host down, or every eligible host
   failed at runtime → `unavailable_model_policy`:
   - `fallback` (default, intentional for this app): default model, then
     the next reachable model in `model_order`, skipping models already
     tried this request. Hosts on this path are currently taken in
     endpoint order, not load-sorted (see §8).
   - `error`: HTTP 404 `model_not_found`.
6. No `model` in the body: same as fallback (default, then order). 404
   only if nothing is reachable.

The **request** `model` is rewritten to `serve_model`. The **response is
not rewritten** — the client sees whatever the upstream put in `model`
(typically the served id). Distinguishing requested vs served is the
access log (`requested` / `served` / `note`) and inspect (`i`).

## 6. Data model & persistence

`config.json` structure:

| field | type | purpose |
|---|---|---|
| `endpoints[]` | array | id, name, base_url, api_key, enabled, order, check_interval_s, scrape_metrics |
| `default_model` | str | `"default"` alias and first fallback preference |
| `unavailable_model_policy` | `"error"`\|`"fallback"` | 404 vs walk the fallback chain |
| `model_order` | array | MODELS-window order (`+`/`-`); rest of the fallback chain |
| `proxy.host` / `proxy.port` | str/int | local listener |

Endpoint `order` is re-normalised to `0..n-1` on save.

## 7. Security considerations

- Listener is plain HTTP. Fine on loopback / a trusted LAN; do not expose
  it on an untrusted network without a TLS terminator in front.
- API keys are plaintext in `config.json` (`chmod 600` on save).
- Code default bind is `127.0.0.1`. A config that sets `0.0.0.0` makes the
  proxy reachable by anyone on the network with **no client auth**.
- Only `content-type`, `accept`, `authorization`, and `x-*` request
  headers are forwarded. A configured endpoint key overwrites
  `authorization`.

## 8. Known limitations

- **Fallback hosts are not load-sorted.** Direct matches use
  `_eligible_online`; `_pick_fallback_target` takes the first online host
  in endpoint priority order.
- **`ClientTimeout(sock_read=120)`.** Two minutes without a byte from
  upstream is treated as a transport failure and can kick failover /
  fallback. Slow prefill and thinking models can hit this.
- The `running` Prometheus matcher can also hit
  `vllm:num_requests_swapped`, which distorts load pick.
- Truncated SSE after partial delivery is closed with a synthetic chunk
  `finish_reason: "length"` plus `[DONE]`. The access `note` says
  `TRUNCATED`; clients may still read that as max_tokens.
- Checker probes share the TUI loop. A slow `/models` or `/metrics` (or
  `r` against many dead hosts) can hitch the UI.
- Capabilities are guessed from model names. The fallback chain does not
  filter vision vs text vs embeddings — by design for this audience.
- Token usage on the access log comes from upstream `usage` when present;
  otherwise 0. SSE replies are accumulated from deltas.
- Header forwarding is narrow; some clients lose custom non-`x-` headers.

## 9. Testing

Pytest suite in `tests/`, mock aiohttp upstreams on **ephemeral ports**,
isolated temp configs (safe to run in parallel):

- `tests/test_proxy.py` — routing, load-aware pick, failover, fallback
  chain, `/v1/models` accumulation, streaming.
- `tests/test_checker.py` — probing, capabilities, metrics, tokens/s rate.
- `tests/test_app.py` — Textual Pilot TUI, `r` probing, runtime add is
  probed automatically (no `r` needed), and endpoint persistence across a
  simulated restart, plus ChatModal bind.

```bash
.venv/bin/python -m pytest tests/
```

See DEVELOPMENT.md.
