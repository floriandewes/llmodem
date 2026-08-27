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

Tabs are in place; only **General** is populated for now.

Two independent policies, persisted in `config.json`:

**When every endpoint that serves the requested model is down**
(`offline_policy`):

| value | behaviour |
|---|---|
| `error` (default) | OpenAI-shaped JSON error, HTTP **503**, code `endpoint_down` |
| `message` | Chat/completions: HTTP 200 synthetic assistant message (“endpoints are down”). Other actions: same 503 error (an embedding vector cannot carry a notice) |
| `fallback` | Reroute to the default model on an **online** endpoint |

**When the requested model is unknown** (no enabled endpoint has advertised
it) (`unknown_model_policy`):

| value | behaviour |
|---|---|
| `fallback` | Silent rewrite onto the default model (old behaviour) |
| `fallback_notice` (default for new configs) | Rewrite onto the default model **and** insert a leading `system` message (`[llmodem] …`) so an agent can adapt. Completions: prepended to `prompt` |
| `error` | OpenAI-shaped JSON error, HTTP **404**, code `model_not_found` |

A request with **no** `model` field always picks the default online model; it
does not 404.

**Model fallback chain** (`model_fallback_enabled`, default **off**): an
opt-in extension of fallback resolution. When enabled, fallback tries the
**default model** first, and if the default model is itself unreachable,
walks an ordered chain of the other currently-reachable models in the
**user's model order** (set in the MODELS window with `+`/`-`, persisted as
`model_order`) and serves the first one that has an online
endpoint — rewriting the model name exactly like any other fallback, recorded
in the access-log note. It applies to every fallback path (offline fallback,
unknown-model fallback/notice, and bare no-model requests), since all of those
already resolve through the default model. If *no* model is reachable it still
errors. Toggle under Settings (`s`); persists in `config.json` as
`model_fallback_enabled`. The chain deliberately follows **model order, not
endpoint priority.**

`fallback_policy` was removed entirely (no longer written or read). The two
settings above fully replace it.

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
  try the next online host that has the same model before applying
  `offline_policy`. Keep it simple: one retry, same request body.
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

- README install path still says `~/quantenland.ai/llmodem` (this tree is
  `llmodem-dev`) and Python 3.14 while `requires-python` is `>=3.11`.
- `LOG_PATH` is defined and unused. Either log to it or delete it.
- `_CONTENT_TYPES` in `proxy.py` and `NGINX_DEFAULT` in `checker.py` are
  dead.

---

## Deliberately later (production-shaped, not this app yet)

These were in the original review. They stay on the list so they are not
forgotten, but they are **not** the next work for an experimental vLLM
switcher:

- Split TUI and proxy into two processes / a daemon. Quitting the TUI
  currently kills the listener — acceptable while you are sitting in the
  TUI on purpose.
- Session affinity / prefix-cache stickiness.
- TLS on the local listener, listener auth, keyring for API keys.
- Capability-confirmed routing (don’t even *offer* vision fallback from a
  name regex).
- The proxy’s own Prometheus `/metrics`.
- XDG config dir (`~/.config/llmodem`) — keep
  `~/quantenland.ai/llmodem/config.json` + `LLMODEM_DIR` for now.

---

## Defaults (new configs)

| key | default | why |
|---|---|---|
| `offline_policy` | `error` | A down box should be loud, not a silent wrong model |
| `unknown_model_policy` | `fallback_notice` | Models appear and vanish; agents should see the substitution |

Existing `config.json` files pick these up on next save. Old
`fallback_policy` is ignored by the router.
