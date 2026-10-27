# Proposed fixes

Review follow-up for `llmodem-dev`. This is an **experimental** switcher for a
fleet of often-changing vLLM endpoints, not a production gateway. Fixes below
are scoped that way: correctness and operability first, “run it as a 24/7
daemon” last.

Status: **done** = in the tree now. **open** = still worth doing later.

---

## Done in this change

### Routing: down endpoints get no traffic

A request is only forwarded to an endpoint with `online is True` (the last
checker probe succeeded). `enabled` but `DOWN` / still `checking…` never
receives proxied traffic.

The checker still **keeps** the last discovered model list on a down box so
the TUI can show what that host used to serve. Routing simply ignores it.

### Settings popup (`s`) — General tab

A **single** routing policy, persisted in `config.json` as
`unavailable_model_policy`:

**When the requested model is not available** (not advertised on any enabled
endpoint, every host serving it down, or all online attempts failed):

| value | behaviour |
|---|---|
| `fallback` (default) | Serve the **default model** on an online endpoint; if it is not reachable, the next reachable model in the user's model order |
| `error` | OpenAI-shaped JSON error, HTTP **404**, code `model_not_found` |

The **default model** is reachable under the literal model name `default` (and
is listed in `/v1/models`). Fallback resolution is fixed — default model first,
then reachable models in the MODELS-window order; there is no separate
"fallback chain" toggle.

A request with **no** `model` field always picks the default model, then the
next reachable model in order; it does not 404 unless nothing is reachable.

`offline_policy`, `unknown_model_policy`, `model_fallback_enabled` and the
synthetic-200 / agent-notice behaviours were **removed** entirely (no longer
written or read); `default_endpoint_id` was removed from routing (model-based
only). The single setting above fully replaces them.

### Catch-all `/v1/*` forwards the rest of the path

Named routes stay as they are (`/v1/chat/completions`, `/embeddings`, …).
Anything else under `/v1/` is forwarded to `{endpoint}/v1/{tail}` plus the
query string.

That is the right behaviour for an OpenAI-compatible proxy: vLLM speaks the
usual `/v1/chat/completions` (already a named route). Newer paths such as
`/v1/responses`, `/v1/files`, `/v1/batches` are passed through. If the
upstream does not implement them, the client gets **that** server’s 404
instead of a silently truncated URL hitting `{endpoint}/v1`.

### Access log column shift

`AccessRecord.as_row()` now emits eight fields matching the table headers:
`time`, `ep`, `requested`, `served`, `action`, `st`, `dur`, `note`.
`served_model` was recorded but dropped, so `action` had been showing up
under **served**.

---

## Open — worth doing next (still experimental)

> **Status: all items below are now DONE** in this tree (see `fixes.md`,
> which is kept as the authoritative backlog and now records everything below
> as complete). They are listed here only for history.

### P1 — routing / proxy

- **Mid-flight failover.** If the chosen online endpoint 5xxs or times out,
  try the next online host that has the same model before applying the
  unavailable-model policy. Keep it simple: one retry, same request body.
- **`r` does not actually probe.** `action_refresh` only reconciles checker
  tasks. Make `r` call `_check` immediately on every enabled endpoint.
- **Load is display-only.** Queue / GPU / running are scraped then ignored.
  For a changing vLLM fleet the high-value next step is: among *online*
  endpoints that have the model, prefer lowest `queue` (then lowest
  `running`). No session affinity needed yet.
- **`tokens/s` is a counter.** `vllm:iteration_tokens_total` is cumulative,
  not a rate, and the extractor can also match `vllm_num_preemptions_total`.
  Either compute a delta over the check interval or stop labelling it `t/s`.
- **Streaming Content-Type.** If the client sent `stream: true` but upstream
  returns JSON, do not force `text/event-stream`. Relay what upstream sent.
- **`/v1/models` last-writer-wins.** Two hosts serving the same id show a
  single `owned_by`. Accumulate `endpoints: [...]` instead.
- **ChatModal binds `127.0.0.1`.** Use `proxy_host` when it is a real bind
  address; when it is `0.0.0.0`, keep `127.0.0.1`.

### P1 — runtime hygiene (cheap, still useful on a LAN)

- Reuse one `aiohttp.ClientSession` (proxy) and one `httpx.AsyncClient`
  (checker) for the process lifetime. Right now every request/probe opens a
  new client. Not a daemon problem — just extra handshake latency.
- Atomic `config.json` write (`*.tmp` + `os.replace`) so a crash mid-save
  cannot truncate the file.
- `chmod 600` on `config.json` (API keys are plaintext). Fine for a laptop;
  still worth doing.

### P1 — TUI leftovers

- Restore **reorder** keys (they exist as `action_move_up/down` with no
  Binding; README still mentions move up/down). Cursor-only nav made WASD go
  away; add `+`/`-` to move the selected row (endpoint *or* model), which does
  not fight ↑/↓ selection (and works on international keyboards and macOS
  Terminal, where Ctrl+arrow is unreliable).
- Settings tabs are ready for **Proxy** (bind host/port) and **Checker**
  (interval, scrape on/off globally) later. Not required.

### P2 — tests / packaging

- Move the three scripts onto **pytest** + ephemeral ports. They share
  `.test-config.json` and fixed ports `10001–10003` / `18000` / `18001`, so
  they cannot run in parallel.
- Chat Pilot test treats any non-empty assistant string as success
  (including a 502 error body). Assert on a real upstream or on a stub.
- Cover: streaming relay, `r` triggers a probe, load-based pick (once it
  exists).

### P2 — docs drift (after the remaining code changes)

- README install path no longer hardcodes `~/quantenland.ai/llmodem` — it uses
  `<your clone>`, and `requires-python` is `>=3.11` (not 3.14).
- `LOG_PATH` is defined and unused. Either log to it or delete it.
- `_CONTENT_TYPES` in `proxy.py` and `NGINX_DEFAULT` in `checker.py` are
  dead.

---

## Deliberately later (production-shaped, not this app yet)

These were in the original review. They stay on the list so they are not
forgotten, but they are **not** the next work for an experimental vLLM
switcher:

- **Split TUI and proxy into two processes / a daemon — DONE.** `llmodem
  daemon` owns the proxy/checker/config/stats and a loopback management API;
  `llmodem tui` is a client and quitting it leaves the proxy running. See
  `docs/DAEMON.md` and `docs/ROADMAP.md`.
- **Docker-compatible distribution — DONE.** Multi-stage non-root image,
  `/data` volume, env overrides, healthcheck, compose example, CI smoke test;
  Textual is an optional extra. See `docs/DOCKER.md`.
- **Browser UI — DONE.** Daemon-hosted session-protected web UI/BFF with
  endpoints/models/settings/status/access/logs/chat, custom CSS, CSRF and
  security headers. See `docs/WEBUI.md`.
- Session affinity / prefix-cache stickiness.
- TLS on the local listener, keyring for API keys. (A simple listener
  access token is now implemented — see Settings `s` / `proxy.token`.)
- Capability-confirmed routing (don’t even *offer* vision fallback from a
  name regex). Audio/embedding/image service routing uses the name-based
  capability, and an endpoint can now **declare** its service in the add/edit
  form (overriding the heuristic for odd checkpoint names); confirming vision
  automatically is still later.
- The proxy’s own Prometheus `/metrics`.
- XDG config dir (`~/.config/llmodem`) — config currently lives in the project
  root (no fixed path) and is redirectable via `LLMODEM_DIR`; `~/.config` stays
  a future option.

---

## Defaults (new configs)

| key | default | why |
|---|---|---|
| `unavailable_model_policy` | `fallback` | Preserves the working setup: requests keep being answered, rerouted to the default (then next reachable) model |

Existing `config.json` files with the old keys are tolerated (their removed
fields are ignored on load; the new key is picked up on next save).
