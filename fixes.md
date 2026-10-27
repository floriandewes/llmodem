# Remaining fixes

All items below the "Later" line are **done** in this tree (branch
`cursor/settings-online-routing`). This file is kept as the single source of
truth for the items that were on the backlog; the "Later" section is
production-shaped work that is intentionally **not** part of this experimental
vLLM switcher.

Items still under **Later** are real, but they are production-shaped and not
the next work.

---

## Routing / proxy — DONE

- **Unified unavailable-model policy ("default" alias + single fallback).**
  The separate `offline_policy` / `unknown_model_policy` / `model_fallback_enabled`
  knobs and the synthetic-200 / notice behaviours were removed. There is now
  **one** setting, `unavailable_model_policy` (`error` | `fallback`): when a
  requested model is not available (unadvertised, all hosts down, or every
  online attempt failed) llmodem either returns **HTTP 404** `model_not_found`
  or falls back onto the **default model**, then the next reachable model in
  the user's model order. If a chosen fallback model's upstream fails at
  runtime, the chain **continues** to the next reachable model (rather than
  returning 502) — a flaky default degrades instead of erroring; only when the
  whole chain fails does llmodem surface `502 proxy_error`. The default model
  is also reachable under the model name `default` (and listed in
  `/v1/models`). `default_endpoint_id` was removed from routing — resolution
  is model-based only.

- **Streaming resilience (stream-drop failover + well-formed EOF).** A stream
  that the upstream cuts before delivering any SSE data now raises
  `_UpstreamFailed` and fails over to the next eligible online host (deferred
  response commit — nothing is sent to the client until the first upstream
  chunk). A stream that is cut *after* partial delivery (no `[DONE]` /
  `finish_reason`) is terminated with a synthetic terminal chunk + `[DONE]` so
  clients never see a dangling / "incomplete chunked read" body, and is
  recorded with a `TRUNCATED` note in the access log. This stops flaky
  upstreams from silently truncating replies end-to-end (observed as Hermes'
  "Response truncated — stream ended before completion").
- **Mid-flight failover.** If the chosen online endpoint 5xxs or times out,
  the proxy retries the next eligible online host that serves the same model
  (lowest load first) — one retry, same request body — before applying the
  unavailable-model policy. A non-5xx upstream response (e.g. 4xx) is relayed,
  not retried.
- **`r` probes now.** `action_refresh` runs an immediate `_check` on every
  enabled endpoint (reusing the checker's shared client), not just task
  reconciliation.
- **Load-aware pick.** Among *online* endpoints that have the requested model,
  routing prefers lowest `queue`, then lowest `running`, then the existing
  priority order.
- **`tokens/s` is a real rate.** The scraper returns a cumulative
  `tokens_total`; the checker derives a genuine tokens/s rate as its delta over
  the check interval. `vllm_num_preemptions_total` is no longer matched.
- **`/v1/models` accumulates.** Each model id aggregates every serving
  endpoint into `endpoints: [...]` (and `owned_by` lists them); no more
  last-writer-wins.
- **ChatModal bind address.** Uses `proxy_host` when it is a real bind
  address; keeps `127.0.0.1` for the `0.0.0.0` catch-all.
- **`fallback_policy` removed.** Dead symbol deleted from code and config.
- **Whisper speech-to-text is a supported service.** `/v1/audio/transcriptions`
  (multipart) now has its `model` form field read for routing, so a request for
  `whisper-1` reaches the whisper endpoint instead of the default chat model.
  Routing is capability-aware per service: `audio/transcriptions` and
  `audio/speech` require the `audio` capability, `embeddings` requires
  `embedding`, `images/generations` requires `image`, and text services refuse
  audio/embedding/image models — so an audio request never falls back onto a
  chat model and vice versa. A fallback onto a different audio model rewrites
  the multipart `model` field. The MODELS window adds a **service** column
  (`chat`, `audio`, `embedding`, `image`, `chat (vision)`).

## Runtime — DONE

- **Event-loop isolation for the proxy (streaming reliability).** The HTTP
  server no longer runs on the Textual TUI asyncio loop. `Proxy.start()` now
  serves on a **dedicated background thread + its own event loop**, so TUI
  rendering and the checker's HTTP probes can no longer stall in-flight SSE
  relays. Such stalls previously teardown the client connection mid-stream
  (clients see "incomplete chunked read" / "Response truncated — stream ended
  before completion") even when the upstream and the relay itself were healthy.
  Streaming is fully preserved; this only isolates the network I/O loop.
- One `aiohttp.ClientSession` (proxy) and one `httpx.AsyncClient` (checker) are
  reused for the process lifetime and closed on shutdown.
- `Registry.save()` writes `*.tmp` then `os.replace` (atomic), then `chmod
  600` since `config.json` holds API keys in plaintext.

## TUI — DONE

- Priority reorder keys bound: `+` moves the selection up, `-` moves it down.
  They do not conflict with ↑/↓ selection.
- Settings tabs still only populate **General** (Proxy / Checker tabs are an
  optional later item, deliberately not added).

## Tests — DONE

- Converted the three standalone scripts to a **pytest** suite in `tests/`
  with ephemeral ports and per-test temp configs, so they run in parallel
  (verified under `pytest -n 3`).
- Coverage added for: mid-flight failover (retry + exhaustion→unavailable
  policy),
  load-based pick (queue, running, priority tiebreak), `r` actually probing,
  streaming relay, `/v1/models` endpoint accumulation, and the ChatModal using
  the correct bind address.
- The Chat Pilot test asserts a **genuine upstream reply** (real mock tag), not
  merely a non-empty string, and verifies a non-2xx error body is surfaced as
  an error rather than a successful assistant reply.

## Docs / dead code — DONE

- README install path + Python-version drift corrected (`>=3.11`).
- `LOG_PATH` (endpoints.py), `_CONTENT_TYPES` (proxy.py), `NGINX_DEFAULT`
  (checker.py) deleted.
- `ARCHITECTURE.md` / `MODULES.md` / `API.md` updated to reflect the new
  load-aware, failover router and the removal of `fallback_policy`.

---

## Audio uploads & probe resilience — DONE

- **Request-body cap raised and made configurable.** `web.Application` was
  built with aiohttp's 1 MiB default, so a 25 MB episode (and even a 2 MB WAV)
  got `413` before reaching whisper. The proxy now uses
  `client_max_size=registry.max_body_bytes`, default **512 MB**, with a
  **Settings → Audio** tab holding the cap on/off switch, the max size in MB,
  and the max concurrent audio jobs. `Proxy.update_limits()` re-applies it
  live (aiohttp reads `_client_max_size` per request).
- **Whisper checkpoints with no name hints now route.** `_AUDIO_HINTS` matches
  `large-v[0-9]` too, so `large-v3-turbo` is detected as audio; and every
  endpoint has a persisted **`service`** declaration (`auto`/`chat`/`audio`/
  `embedding`/`image`, set in the add/edit form) that pins its models to one
  service, for odd names such as `llm-small`. This makes `model="default"`
  audio fall through to the whisper endpoint instead of 404ing when the global
  default is a chat model.
- **Transient 404 after a long job fixed.** A `/models` probe timeout while a
  whisper worker was busy marked the endpoint down until the next 30 s tick.
  The checker now treats timeout/5xx as *soft* failures debounced over two
  consecutive probes (connection errors stay immediate), the probe timeout is
  30 s, and audio jobs are serialised via a semaphore (`max_concurrent_audio`,
  default 1) so the worker is not overloaded.

## Daemon split — DONE

- **TUI and proxy are now separate processes.** `llmodem daemon` owns the
  proxy, checker, config writes, stats and a loopback management API;
  `llmodem tui` attaches as a client and no longer stops the listener on quit.
  Added `llmodem start|stop|status`, PID/liveness files, daemon log buffering,
  management-token auth, remote access-record/log retrieval, and a real
  daemon subprocess test suite. The historical in-process mode remains only as
  the embedded test/`--embedded` backend. See `docs/ROADMAP.md` and
  `docs/DAEMON.md`.

## Docker distribution — DONE

- **Docker-compatible image.** Multi-stage `Dockerfile` builds wheels then runs
  the headless daemon as non-root UID/GID 10001 with `LLMODEM_DIR=/data`, a
  named/bind volume, healthcheck, SIGTERM handling, and exposed proxy/control
  ports. Added `docker-compose.yml`, `.dockerignore`, `docs/DOCKER.md`, a
  CI smoke script (`scripts/docker-smoke.sh`), and a GitHub Actions workflow.
  Environment overrides (`LLMODEM_PROXY_*`, `LLMODEM_MANAGEMENT_*`) take
  precedence over config; Textual is now an optional `tui` extra so the daemon
  image has no terminal dependency. See `docs/ROADMAP.md` Step 2.

## Web UI — DONE

- **Browser interface.** The daemon serves a session-protected web UI/BFF on a
  separate listener (default `127.0.0.1:8080`). It covers endpoints, models,
  settings, live status/metrics, access inspection, logs, and streaming chat.
  Uses self-contained HTML/CSS and vanilla ES modules, with a separate web token, signed
  HttpOnly sessions, CSRF enforcement, rate limiting, and security headers.
  The browser never receives the management token. Docker exposes 8080;
  docs in `docs/WEBUI.md`, tests in `tests/test_web.py`. See
  `docs/ROADMAP.md` Step 3.

## Later (not this app yet)

- Session affinity / prefix-cache stickiness.
- TLS on the local listener, listener auth, keyring for API keys.
- Capability-confirmed routing (do not trust vision/audio from a name regex).
- The proxy’s own Prometheus `/metrics`.
- XDG config dir. Config currently lives in the project root (no fixed path),
  redirectable via `LLMODEM_DIR`; `~/.config/llmodem` remains a future option.
- Settings tabs for **Proxy** (bind host/port) and **Checker** (interval,
  global scrape on/off). Only **General** is populated.
- Optional browser UI enhancements (server-side sessions, WebSocket live
  updates, TLS listener) — the current BFF/UI is implemented.
