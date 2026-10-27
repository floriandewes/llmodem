# llmodem ("buzzard") — transparent OpenAI-compatible endpoint switch + router

Alias: **buzzard**.

Multi-endpoint management, routing and monitoring for your changing LLM
infrastructure. Runs a **local OpenAI-compatible proxy** that your other tools
point at (default `http://127.0.0.1:8000/v1`), a **Textual TUI**, and a
browser UI to manage it. The proxy runs as a separate **daemon**, so closing
the TUI or browser does not stop the listener; a local management API and a
session-protected web BFF are the control planes.

## What it does

- **Transparent proxy**: point any tool at `http://127.0.0.1:8000/v1`.
  llmodem routes the request to the best *online* endpoint that serves the
  requested model and rewrites model names in both directions. Among online
  endpoints that have the model it prefers the lowest loaded (queue, then
  running), falling back to the priority order as the tiebreak; a chosen
  endpoint that 5xxs or times out triggers one failover to the next eligible
  online host before `unavailable_model_policy` applies.
- **Whisper speech-to-text**: `/v1/audio/transcriptions` (and `/v1/audio/speech`)
  are first-class **audio** services. A multipart transcription's `model` form
  field is read and routed like any other model, so a request for
  `whisper-1` reaches the endpoint serving that whisper checkpoint instead of
  the default chat model. Audio requests never fall back onto a text model,
  and text requests never fall back onto a whisper model; a fallback onto a
  different audio model rewrites the form's `model` field too. The MODELS
  window labels each model with its **service** (`chat`, `audio`, `embedding`,
  `image`, `chat (vision)`) so whisper endpoints are easy to spot.
  Whisper-named checkpoints (`whisper-*`, `large-v3-turbo`, …) are recognised
  automatically; for an oddly-named checkpoint use the **Service** selector in
  the add/edit endpoint form (`e`) and set it to **audio**. As with every
  endpoint, the whisper server must expose `/v1/models` for llmodem to
  discover it and mark it online — OpenAI-compatible whisper servers such as
  faster-whisper-server / speaches do.
- **Audio settings**: Settings (`s`) has an **Audio** tab that controls the
  proxy's request-body cap (a switch plus a max size in MB; default on, 512
  MB) so large uploads like a 25 MB episode are not rejected by the default
  1 MiB aiohttp limit, and the **max concurrent audio jobs** (default 1) so
  whisper jobs are serialised instead of overloading the worker. Changes
  apply live, without restarting the listener.
- **`default` model**: the configured default model is reachable under the
  literal model name `default`. Faithful clients that only know how to say
  "default" get the default model without knowing its real id.
- **Fallback**: in Settings (`s`) you choose what happens when a requested
  model is **not available** — either an **HTTP 404** `model_not_found`, or a
  fallback onto the **default model** (then the next model in your model
  order). Down endpoints never receive traffic.
  See `docs/PROPOSED_FIXES.md`.
- **Proxy access token**: the **Security** tab in Settings (`s`) has a
  **switch** that turns token enforcement on/off, plus a field to store the
  token. Switch **on** →
  every `/v1` request must present the token as `Authorization: Bearer
  <token>` (or `X-Api-Key`), else `/v1` returns **401** `invalid_api_key`
  (fails closed if no token is set). Switch **off** → the listener is open and
  any stored token is ignored; the token is kept so you can re-enable it
  later. `/health` is never gated, and the in-app chat window sends the token
  automatically.
- **Fallback chain**: the fallback resolution is fixed and not separately
  toggleable — it always targets the **default model** first, and if *that* is
  unreachable, walks the other currently-reachable models in **your model
  order** instead of erroring. Model order is set in the MODELS window with
  `+` / `-` (same gesture as endpoints), persisted in `config.json` as
  `model_order`.
- **Background engine**: constantly checks endpoint availability, discovers
  available models, guesses capabilities (vision / embedding / image / audio
  from model names, or the endpoint's declared service), and scrapes
  Prometheus `/metrics` where available (vLLM tokens/s, queue length, running
  requests, GPU utilisation). Audio capability is used for routing (see the
  Whisper bullet), not just display. A single slow `/models` probe (e.g. while
  a busy whisper worker is transcribing) does not mark the endpoint down:
  timeouts/5xx are debounced over two consecutive probes, and only connection
  failures take a host out immediately.
- **TUI (Textual)**: coloured status table with an **address** column
  (`host:port`) next to each endpoint name, add/remove/rename endpoints, move
  endpoints up/down the priority order, pick the default model, live stats +
  access log. The ENDPOINTS window is selected on startup, and every pop-up
  is **80% of the screen, centred horizontally and vertically**, so the layout
  stays stable.
- **In-TUI debug log**: application log/error output is captured into a
  collapsible window at the bottom of the screen (`l` to collapse/expand)
  instead of printing over the top of the terminal — so it no longer corrupts
  the display. Messages are only shown while the window is open (a bounded
  history is kept and shown again on re-open).
- **Record inspection**: select a row in the ACCESS window and press `i` for
  a detail view — the exact prompt and answer, per-request latency, token
  usage, and routing note, in full (bounded only by the ACCESS window's
  500-record buffer).
- **URL autocomplete / normalisation**: typing `10.10.1.11:8000` becomes
  `http://10.10.1.11:8000/v1`. The endpoint name is auto-proposed as
  **`host:port`** (e.g. `10.10.1.11:8000`), so two servers on the same host but
  different ports get distinct names; edit the name field to override it.

## Versioning

Version numbers follow a strict **patch-increment-only** convention: each
committed change bumps the **last** component by exactly one, e.g.
`1.0.4 -> 1.0.5`, `0.1.1 -> 0.1.2`. The major and minor components (the first
two numbers) are never changed by routine commits. Version is kept in
`:sync:` at three places — bump all of them together on every commit:

- `pyproject.toml` → `[project] version`
- `llmodem/__init__.py` → `__version__`
- `llmodem/app.py` → `LlmodemApp.TITLE`

## Install & run

```bash
cd <your llmodem clone>
uv venv --python 3.12 .venv        # Python >= 3.11 (requires-python >=3.11)
uv pip install --python .venv/bin/python -e '.[tui,test]'
.venv/bin/python -m llmodem            # auto-start daemon + open TUI
```

The TUI and proxy are **separate processes** now. `python -m llmodem` starts a
headless daemon (proxy + checker + local management API) if one is not already
running, then attaches the Textual UI to it. Quitting the TUI leaves the proxy
running. See [docs/DAEMON.md](docs/DAEMON.md) for the CLI and control API.

```bash
.venv/bin/python -m llmodem start      # detached daemon only
.venv/bin/python -m llmodem status     # daemon health / URLs
.venv/bin/python -m llmodem tui        # attach a TUI
.venv/bin/python -m llmodem tui --no-start
.venv/bin/python -m llmodem tui --embedded  # old single-process mode
.venv/bin/python -m llmodem daemon     # foreground (Docker/systemd)
.venv/bin/python -m llmodem stop
```

In another terminal, test the proxy:

```bash
curl http://127.0.0.1:8000/v1/models | jq '.data[].id'
curl http://127.0.0.1:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"deepseek-v4-flash-0731","messages":[{"role":"user","content":"hi"}]}'
```

## Keys (TUI)

Each window (ENDPOINTS / MODELS / STATS-ACCESS / DEBUG LOG) shares one
identical legend. Navigation is split cleanly:

- **`Tab` / `Shift+Tab` switch windows.** One press moves straight to the next
  real window — the layout wrapper boxes around each window are kept out of the
  focus order so Tab never stalls on them.
- **Arrow keys navigate *within* the current window.** `↑`/`↓` move the
  selection; `←`/`→` move horizontally within the window.

| Key            | Action                              |
|----------------|-------------------------------------|
| `Tab`          | next window                         |
| `Shift+Tab`    | previous window                     |
| `↑` / `↓`      | move selection up / down (in-window)|
| `←` / `→`      | move left / right (in-window)       |
| `+` / `-`      | move selected row up / down (endpoint or model) |
| `n`            | add endpoint                        |
| `e`            | edit / rename selected            |
| `x`            | delete selected                   |
| `m`            | set default model                 |
| `s`            | settings                          |
| `i`            | inspect selected ACCESS record (prompt/answer/stats) |
| `c`            | open chat window                  |
| `h`            | show keyboard reference (help)    |
| `space`        | enable / disable selected         |
| `r`            | trigger check cycle               |
| `l`            | collapse / expand debug log       |
| `q`            | quit (asks for confirmation)      |
| `Ctrl+P`       | command palette (run commands)    |

`h` opens a full keyboard reference listing every key above with a short
description. The on-screen footer repeats this same general legend, leading
with `Tab` and the cursor keys, then the bound commands. `Ctrl+P` opens
Textual's command palette (switch screens, run actions). **Note for macOS
Terminal users:** Terminal may swallow `Ctrl+P`
(it's bound to "Previous Line" in some profiles) before it reaches llmodem —
disable that remap (Terminal → Settings → Keyboard) if the palette doesn't open;
`h` always works regardless.

Enter also edits the selected endpoint, but that's intuitive so it's kept off
the legend. Confirmation popups (delete and quit) are keyboard-only — no
buttons: `y` = yes, `n` / `enter` / `esc` = no, so `enter` on a popup never
triggers the destructive/quit action by accident.

`c` opens a small chat window for quick chit-chat that talks to the LLM through
the local proxy (so traffic is routed/fallbacked and appears in the access
table). The window has its own **model picker** — the request uses whatever is
selected there (it starts at the default model but is never silently forced to
it); move to the picker with `Tab`/`Space` to change it. The `q` quit key asks
"Quit llmodem?" and a stray `q` (or `enter`) won't tear the app down; confirm
with `y`.

## Web UI

With the daemon running, open `http://127.0.0.1:8080/`. The web UI is served by
the daemon and covers endpoints, models, settings, live status/metrics, access
inspection, logs, and chat. The interface is self-contained HTML, CSS, and
vanilla ES modules — no Node build step and no external CDN.

If `web.require_token` is enabled, sign in with the web token. The browser gets
a signed HttpOnly session cookie and a CSRF token; the management API token is
never sent to the browser. See [docs/WEBUI.md](docs/WEBUI.md).

```bash
.venv/bin/python -m llmodem start
# then browse to http://127.0.0.1:8080/
```

## Docker

```bash
docker build -t llmodem .
docker run --rm \
  -p 8000:8000 -p 8080:8080 -p 8765:8765 \
  -v llmodem-data:/data llmodem
```

Or `docker compose up --build`. The image runs the headless daemon as UID
10001, keeps config in `/data`, and exposes the proxy, web UI, and management
API. See [docs/DOCKER.md](docs/DOCKER.md) for env overrides, token enforcement,
volume permissions, and the CI smoke test.

## Config

Configuration is stored as `config.json` **in the project root** (the directory
you cloned into) — it is gitignored, so it is never committed and each checkout
keeps its own settings. To point everything at a different location, export
`LLMODEM_DIR=/some/other/dir` before starting llmodem; the config is then read
and written under `$LLMODEM_DIR/config.json`. The daemon is the only process
that writes this file.

You can edit `config.json` directly if you prefer. To change the proxy port,
set `proxy.port`; to store a token set `proxy.token`, and `proxy.require_token`
is the on/off switch (`true` enforces it, `false`/absent leaves the listener
open unless a legacy token is present). Point your apps at whatever port you
configure here. The Settings → Audio controls persist as
`proxy.body_cap_enabled` (`false` = no body cap), `proxy.max_body_mb`, and
`proxy.max_concurrent_audio`.

The local control plane (used by the TUI) is configured under `management`:
`host` (default `127.0.0.1`), `port` (default `8765`), `token`, and
`require_token`. Keep it on loopback unless you set a token. The daemon also
writes `llmodem-daemon.json` (PID/URLs) and `llmodem-daemon.log` under
`LLMODEM_DIR`.

The browser UI listener is configured under `web`: `host` (default
`127.0.0.1`), `port` (default `8080`), `token`, `require_token`,
`session_secret`, and `secure_cookie`. `web.token` is separate from the
management/proxy tokens. If `require_token` is on and the token is empty, web
login fails closed.

Environment variables override config for container deployments:
`LLMODEM_PROXY_HOST/PORT/TOKEN/REQUIRE_TOKEN`,
`LLMODEM_MANAGEMENT_HOST/PORT/TOKEN/REQUIRE_TOKEN`, and
`LLMODEM_WEB_HOST/PORT/TOKEN/REQUIRE_TOKEN/SESSION_SECRET/SECURE_COOKIE`.
See `docs/DOCKER.md`.

## Files

```
llmodem/
  llmodem/
    app.py        TUI (Textual) + modal menus
    cli.py        llmodem CLI: tui / daemon / start / stop / status
    daemon.py     headless daemon lifecycle, PID/log handling
    control_service.py shared control operations (management API + web BFF)
    management.py local control-plane HTTP API
    control.py    management API client used by the TUI
    backend.py    local (embedded) and daemon TUI backends
    web.py        browser UI/BFF server (session + CSRF)
    web_auth.py   signed session cookie + CSRF helpers
    webui/        static HTML/CSS/JS (vanilla ES modules, no build step)
    proxy.py      transparent OpenAI proxy, routing + fallback
    checker.py    background availability / model / metrics engine
    endpoints.py  config + endpoint registry + URL normalisation
    stats.py      access log + request counters
    metrics.py    prometheus /metrics scraper
    logbuf.py     bounded daemon log buffer for the control plane
  seed_config.py  seed config with known endpoints
  config.json     (generated; gitignored, lives in the project root)
  docs/DAEMON.md  daemon CLI, control API, security notes
  docs/WEBUI.md   browser UI, auth/session/CSRF, BFF API
  docs/DOCKER.md  container image, /data volume, env overrides, smoke test
  Dockerfile      headless non-root daemon image (multi-stage)
  docker-compose.yml
  scripts/docker-smoke.sh
```
