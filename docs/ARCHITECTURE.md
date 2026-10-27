# llmodem — Architecture

> Technical documentation for the llmodem codebase.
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

The two planes share an in-memory `Registry` (config + live state) and a
`Stats` object (counters + access log) **inside the daemon**. The TUI is a
client of the daemon's management API; the browser UI is a session-protected
BFF served by the daemon. Neither frontend owns the proxy/checker.

## 2. Process model & threading

llmodem runs as two processes by default:

- **`llmodem daemon`** (`llmodem.daemon`) — owns `Registry`, `Checker`, `Proxy`,
  `Stats`, config writes, the PID/liveness file, the log buffer, the local
  management API, and the browser UI/BFF. It can run headless
  (Docker/systemd); the container image runs this process as UID 10001 with
  `LLMODEM_DIR=/data` and a healthcheck.
- **`llmodem tui`** (`llmodem.cli` + `llmodem.app`) — Textual UI that attaches
  to a running daemon through `ControlClient`/`DaemonBackend`. Quitting it does
  not stop the proxy.

Inside the daemon:

- The daemon's main asyncio loop owns the checker tasks, the management API
  server, and the browser BFF server.
- The **proxy** (`Proxy`) is an aiohttp `web.Application` served on a dedicated
  background thread + its own event loop, isolating SSE relay I/O from the
  checker/management loop.
- The **checker** (`Checker`) runs one asyncio *task* per enabled endpoint,
  launched via `asyncio.create_task`.
- The **Registry** guards its data structures with a `threading.RLock` (it can
  be touched from aiohttp handler threads as well as the daemon loop), and
  `Stats` similarly protects its counters with an `RLock`.

The legacy single-process mode (`LlmodemApp(registry)` / `LocalBackend`) is
kept for the pytest suite and `--embedded` debugging, but it is not the default
user path.

## 3. Components

```
llmodem/
  app.py        Textual TUI + modal screens + app lifecycle
  cli.py        CLI: tui / daemon / start / stop / status
  daemon.py     headless daemon lifecycle, PID/log handling, signals
  management.py local control-plane HTTP API (state, CRUD, settings, logs)
  control_service.py shared control operations (management + web BFF)
  control.py    ControlClient used by the TUI
  backend.py    LocalBackend (embedded) and DaemonBackend (remote TUI)
  web.py        browser UI/BFF server (sessions, CSRF, chat relay)
  web_auth.py   signed session cookie + CSRF helpers
  webui/        static HTML/CSS/JS (Pico CSS, vanilla ES modules)
  proxy.py      aiohttp OpenAI-compatible proxy (routing, rewriting, fallback)
  checker.py    asyncio background health/model/metrics engine (one task/endpoint)
  endpoints.py  Endpoint + Registry (config, persistence, URL normalisation,
                capability heuristics, control-plane snapshots)
  stats.py      AccessRecord / EndpointStats / Stats (counters + access log)
  metrics.py    Prometheus /metrics scraper + text parser
  logbuf.py     bounded daemon log buffer for the control plane
__main__.py     `python -m llmodem` -> cli.main()
seed_config.py  one-shot config generator with known endpoints
run.sh          launcher for the venv
tests/          test_proxy.py, test_checker.py, test_app.py, test_daemon.py,
                test_docker.py
Dockerfile      headless non-root daemon image (multi-stage)
docker-compose.yml / scripts/docker-smoke.sh / docs/DOCKER.md
```

Dependencies (from `pyproject.toml`): `aiohttp>=3.9` (proxy), `httpx>=0.27`
(checker/metrics/control HTTP); `textual>=0.86` is the optional `tui` extra.
Python >= 3.11.

## 4. Data flow

### 4.1 Inbound request (data path)

```
OpenAI client
  -> POST http://127.0.0.1:8000/v1/chat/completions {model, messages, stream}
       -> Proxy._handle()
            - parses body (JSON, or form/multipart for audio transcription)
            - reads requested_model + stream flag (form `model` field included)
       -> Proxy._resolve(requested_model, action)
            - 1. exact model available? -> highest-priority endpoint with it
            - 2. else fallback per policy (default model + model order), but
                 restricted to models whose capability fits the service
            - returns (endpoint, model_to_serve, note)
       -> Proxy._forward()
            - rewrites "model" in request body to serve_model (JSON or form)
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
  -> daemon snapshot served over the management API -> TUI refresh
```

### 4.2a Control path (TUI -> daemon)

```
TUI action (add/edit/delete/reorder/settings/probe/inspect)
  -> ControlClient (HTTP /api/v1, optional bearer token)
       -> ManagementServer in the daemon
            -> ControlService
            - validates + mutates Registry (single writer)
            - reconciles checker tasks / applies live limits
            - returns a snapshot or command result
  -> TUI refreshes its read-only Registry view from /state
```

### 4.2b Browser path (web UI -> daemon)

```
Browser (Pico CSS + vanilla ES modules)
  -> POST /ui/api/login (web token) -> signed HttpOnly session + CSRF token
  -> /ui/api/* with session cookie (+ X-CSRF-Token for mutations)
       -> WebServer in the daemon
            -> ControlService (same validation/mutations as management API)
            - state snapshots, endpoint/model/settings commands
            - access detail and daemon logs
            - /ui/api/chat relays SSE to the local proxy
```

The browser never receives the management token. Access records are summarised
in state; full prompt/reply is fetched by id only when inspected. Daemon logs
are exposed via `/logs` so the TUI/web log panels have parity with the old
single-process mode.

### 4.3 Configuration persistence

`Registry.load()` / `Registry.save()` read and write `config.json`. The config
dir defaults to the **project root** (the directory containing the `llmodem/`
package) — no absolute path is baked in, so the repo runs from anywhere on
disk — and can be redirected with the `LLMODEM_DIR` environment variable
(`config.json` then lives at `$LLMODEM_DIR/config.json`). Passing a `path`
argument to the `Registry` constructor overrides the location for that instance.
Runtime probe results (`online`,
`latency`, `models`, `capabilities`, `metrics`) are **not** persisted — they are
recomputed on each startup.

## 5. Routing policy (`Proxy._resolve`)

Given a requested model:

1. **Eligible set** = enabled endpoints that are *online* and have advertised
   the model (`Registry.find_online_endpoints_with_model`).
2. **Load-aware pick** — sort that set by `(queue, running, priority order)`
   (lowest queue, then lowest running, then the existing priority order).
   Missing load data sorts last.
3. **Mid-flight failover** — forward to the first choice; if it 5xxs or times
   out, retry **one** other eligible online endpoint with the same body. A
   non-5xx upstream response (e.g. 404/422) is relayed to the client, not
   retried.
4. If the requested model is **not available** — unadvertised, every host
   serving it down, or every eligible host failed at runtime — → the single
   `unavailable_model_policy` decides (it is always **one thing**, see below).
5. The `"default"` model alias resolves to the configured default model and is
   handled identically to any other requested model (serve it if reachable,
   otherwise the unavailable policy).
6. **No endpoints configured / nothing reachable** → `404 model_not_found`.
7. **Service capability** — the proxied action determines a required
   capability (`embeddings`→embedding, `images/generations`→image,
   `audio/transcriptions` & `audio/speech`→audio; everything else is a text
   service). Fallback candidates are filtered by it, so an audio (whisper)
   request is never replayed onto a chat model and a chat request is never
   sent to an audio/embedding/image model, even when the user's model order
   would put it first. A model's capability comes from the name heuristic, or
   from the endpoint's declared `service` (`Endpoint.service`, set in the
   add/edit form), which pins every model on that host to one service so
   oddly-named checkpoints (e.g. `large-v3-turbo`) still route correctly.
   Audio transcription (multipart) has its `model` field read for routing and
   rewritten on fallback, and audio jobs are serialised (concurrency 1 by
   default).

Model names are rewritten in **both** the outgoing request and the response so
the client sees a stable, consistent model id.

## 6. Data model & persistence

`config.json` structure:

| field | type | purpose |
|---|---|---|
| `endpoints[]` | array | ordered list of endpoint configs (id, name, base_url, api_key, enabled, order, check_interval_s, scrape_metrics) |
| `default_model` | str | the model reachable under the `"default"` alias and preferred by fallback |
| `unavailable_model_policy` | `"error"`\|`"fallback"` | behaviour when the requested model is not available (404, or fallback to default → next reachable) |
| `model_order` | array | user's model preference order; drives the fallback chain |
| `proxy.host` / `proxy.port` | str/int | local listener address |
| `management.host` / `management.port` | str/int | local control-plane listener (loopback by default) |
| `management.token` / `management.require_token` | str/bool | optional bearer token for the control plane |
| `web.host` / `web.port` | str/int | browser UI listener (loopback by default) |
| `web.token` / `web.require_token` | str/bool | browser login token + enforcement |
| `web.session_secret` / `web.secure_cookie` | str/bool | session signing secret and HTTPS cookie flag |

Runtime files under `LLMODEM_DIR`: `llmodem-daemon.json` (pid, URLs, config
path) and `llmodem-daemon.log` (detached daemon output).

Environment overrides take precedence over `config.json` (and apply even when
no config exists): `LLMODEM_PROXY_HOST/PORT/TOKEN/REQUIRE_TOKEN` and
`LLMODEM_MANAGEMENT_HOST/PORT/TOKEN/REQUIRE_TOKEN`. This is how the Docker image
binds the control plane to `0.0.0.0` and uses `/data` without baking a config.

`save()` writes atomically (tmp + `os.replace`) and `chmod 600`s the file
because API keys are stored in plaintext.

Endpoint `order` is a derived field — `Registry.save()` re-normalises order
indices to `0..n-1` before writing, so order is always contiguous.

## 7. Security considerations

- Proxied traffic is **unencrypted** by default (`http://`). For LAN use this is
  fine; for anything crossing untrusted networks, terminate TLS in front or use
  `https://` endpoints and add TLS to the proxy itself (not currently
  implemented).
- API keys are stored **in plaintext** in `config.json` (the file is `chmod
  600` on save). The local listener (`0.0.0.0:8000` in the shipped config) is
  open on all interfaces — anyone on the network can reach the proxy and, in
  turn, the configured backends. Authentication is optional: the **Security**
  tab in Settings (`s`) has an on/off switch plus a token; when enabled, every
  `/v1` request must send `Authorization: Bearer <token>` (or `X-Api-Key`),
  else it gets **401**. When disabled (or no token set) the listener is open.
  `/health` is never gated.
- Only a fixed subset of upstream headers are forwarded (`content-type`,
  `accept`, `authorization`, and any `x-*` headers) — other headers are not
  passed through.
- The web listener binds `0.0.0.0` per the shipped `config.json`, while the
  documented default in code is `127.0.0.1`. Review which you actually want.
- The management API can read API keys and mutate the whole config. It binds
  loopback by default; if exposed, enable `management.require_token` with a
  token. `/api/v1/health` is intentionally ungated for liveness/auto-start.
- The web UI binds loopback by default. It uses a separate `web.token`, signed
  HttpOnly session cookies, and CSRF headers for mutations. The browser never
  sees the management token. `/ui/health` is ungated. Proxy, management, and
  web token enforcement are independent.

## 8. Known limitations

- Request/response streaming works, but token counting is heuristic (chunk
  snapping), not byte-exact.
- The proxy caps a request body at `proxy.max_body_mb` (default 512 MB, on;
  `proxy.body_cap_enabled` off means no cap). Over the cap returns `413`.
- Audio jobs are serialised by `proxy.max_concurrent_audio` (default 1);
  extra requests wait rather than running in parallel.
- A single soft probe failure (timeout / 5xx) no longer marks an endpoint
  down; two consecutive soft failures are required, while connection errors
  take effect immediately.
- Capabilities (vision/embedding/image/audio) are **guessed from model names**
  by default, not confirmed — these can be wrong for exotic naming schemes.
  Audio is used for service routing (whisper STT), so a misnamed whisper
  checkpoint is only recognised if the endpoint declares its Service
  explicitly (or the name matches the `large-v[0-9]` / whisper heuristics).
- Prometheus scraping targets both `/metrics` and `${base_without_/v1}/metrics`;
  it is opportunistic and best-effort. `tokens_s` is a real rate (delta of the
  cumulative counter over the check interval), not the raw counter.
- The proxy makes at most **one** failover attempt to another online endpoint;
  if that also fails, `unavailable_model_policy` applies. A mid-stream failure
  after the response has started is committed (best effort), not retried.
- Header forwarding is intentionally narrow, so some clients may lose
  custom headers.

## 9. Testing

Headless integration/smoke tests live in `tests/` as a **pytest suite**, each
spinning up mock aiohttp upstreams on **ephemeral ports** with isolated temp
configs, so they can be run in parallel:

- `tests/test_proxy.py` — routing, load-aware pick, failover, rewriting,
  fallback, `/v1/models` accumulation, streaming relay.
- `tests/test_checker.py` — probing, capability detection, metrics parsing,
  tokens/s rate derivation.
- `tests/test_app.py` — Textual Pilot-driven TUI smoke test, `r` probing,
  ChatModal bind + genuine-reply assertion (embedded backend).
- `tests/test_daemon.py` — real daemon subprocess: management API, auth,
  endpoint CRUD/probe/access, remote TUI attach, and the split guarantee that
  quitting the TUI leaves the daemon/proxy running.
- `tests/test_docker.py` — environment-override precedence, optional Textual
  dependency, and Docker asset wiring (Dockerfile/compose/smoke script).
- `tests/test_web.py` — web static assets/security headers, login/session/CSRF,
  endpoint CRUD/settings/probing, open-mode sessions, and streaming chat.

Run with `.venv/bin/python -m pytest tests/ [-n N]`.

See DEVELOPMENT.md for details.
