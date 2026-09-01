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
- **Self-healing checker.** A degraded endpoint (down or failed probe) is
  re-probed on a short backoff (`down_retry_s`, default 5s) instead of waiting
  out the full `check_interval_s`, so a host that briefly fails recovers to UP
  on its own as soon as it is reachable again — no manual `r` required.
- `Registry.save()` writes `*.tmp` then `os.replace` (atomic), then `chmod
  600` since `config.json` holds API keys in plaintext.

## TUI — DONE

- Priority reorder keys bound: `+` moves the selection up, `-` moves it down.
  They do not conflict with ↑/↓ selection.
- Settings tabs still only populate **General** (Proxy / Checker tabs are an
  optional later item, deliberately not added).
- **Add/edit probe immediately.** Adding (`n`) or editing (`e`) an endpoint now
  triggers an immediate `_check` of the affected endpoint(s)
  (`_probe_endpoints`), the same probe the `r` key runs, instead of depending
  only on the endpoint's background task being scheduled from the
  modal-dismiss callback. A new/re-pointed host is never left in "checking…"
  until a manual `r`.
- **Persistence regression guard.** `tests/test_app.py` now verifies
  (a) a runtime-added endpoint is probed automatically without `r`, and
  (b) an endpoint added through the modal persists across a simulated restart
  (a fresh `Registry` at the same config path still contains it). Persistence
  itself already uses an atomic `*.tmp` + `os.replace` write; no code change
  was needed, the tests lock the behaviour in.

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

- README install path is this repo (`llmodem-dev`); runtime config remains
  `~/quantenland.ai/llmodem/config.json`. Python example is 3.12,
  `requires-python >=3.11`.
- `LOG_PATH`, `_CONTENT_TYPES`, `NGINX_DEFAULT` deleted.
- `ARCHITECTURE.md` documents the dedicated proxy thread/loop, request-only
  model rewrite, fallback chain, and remaining limitations (fallback host
  pick, `sock_read=120`, swapped-as-running).
- `API.md` / `MODULES.md` / `DEVELOPMENT.md` match that process model.

---

## Later (not this app yet)

- Split TUI and proxy into two processes. Quitting the TUI currently kills
  the listener.
- Session affinity / prefix-cache stickiness.
- TLS on the local listener, listener auth, keyring for API keys.
- Capability-confirmed routing (do not trust vision/audio from a name regex).
- The proxy’s own Prometheus `/metrics`.
- XDG config dir. Keep `~/quantenland.ai/llmodem/config.json` +
  `LLMODEM_DIR` for now.
- Settings tabs for **Proxy** (bind host/port) and **Checker** (interval,
  global scrape on/off). Only **General** is populated.
