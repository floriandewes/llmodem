# llmodem ("buzzard") — transparent OpenAI-compatible endpoint switch + router

Alias: **buzzard**.

Multi-endpoint management, routing and monitoring for your changing LLM
infrastructure. Runs a **local OpenAI-compatible proxy** that your other tools
point at (default `http://127.0.0.1:8000/v1`) and a **Textual TUI** to manage
it.

## What it does

- **Transparent proxy**: point any tool at `http://127.0.0.1:8000/v1`.
  llmodem routes to the best *online* endpoint that serves the requested
  model. The request body's `model` is rewritten to what will actually be
  served; the upstream response is relayed as-is (so you see the served
  id, not a fake original). Among online endpoints that have the model it
  prefers the lowest loaded (queue, then running), then endpoint priority;
  a chosen host that 5xxs or times out triggers one failover to the next
  eligible online host before `unavailable_model_policy` applies.
- **`default` model**: the configured default model is reachable under the
  literal model name `default`. Faithful clients that only know how to say
  "default" get the default model without knowing its real id.
- **Fallback**: in Settings (`s`) you choose what happens when a requested
  model is **not available** — either an **HTTP 404** `model_not_found`, or a
  fallback onto the **default model**, then (if that is unreachable) the next
  reachable model in your model order. Down endpoints never receive traffic.
  This is intentional for experimental fleets — Settings can switch it to
  404 if you want a hard miss. See `docs/ARCHITECTURE.md`.
- **Fallback chain**: the fallback resolution is fixed and not separately
  toggleable — it always targets the **default model** first, and if *that* is
  unreachable, walks the other currently-reachable models in **your model
  order** instead of erroring. Model order is set in the MODELS window with
  `+` / `-` (same gesture as endpoints), persisted in `config.json` as
  `model_order`.
- **Background engine**: constantly checks endpoint availability, discovers
  available models, guesses capabilities (vision / embedding / image / audio
  from model names), and scrapes Prometheus `/metrics` where available
  (vLLM tokens/s, queue length, running requests, GPU utilisation).
- **Immediate probe on add/edit**: adding (`n`) or editing (`e`) an endpoint
  triggers a check of that endpoint right away — the same probe the `r` key
  runs — so a new or re-pointed host is never left in "checking…" state,
  whether or not its background loop has been scheduled yet.
- **Self-recovery (no `r` needed)**: a degraded endpoint (down, or a probe
  that failed) is re-checked on a short backoff (default 5s, per-endpoint
  `down_retry_s`) instead of waiting out the full 30s check interval, so it
  returns to UP on its own as soon as the host is reachable again.
- **TUI (Textual)**: coloured status table, add/remove/rename endpoints,
  move endpoints up/down the priority order, pick the default model, live
  stats + access log.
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
  `http://10.10.1.11:8000/v1`.

## Install & run

```bash
cd ~/quantenland.ai/llmodem-dev     # this repo
uv venv --python 3.12 .venv        # Python >= 3.11
uv pip install --python .venv/bin/python textual aiohttp httpx pytest
.venv/bin/python seed_config.py        # optional: seed with known endpoints
.venv/bin/python -m llmodem            # start TUI + proxy
```

Runtime config (endpoints, keys, bind) is **not** in the repo. It lives at
`~/quantenland.ai/llmodem/config.json` unless you set `LLMODEM_DIR`.

In another terminal, test the proxy:

```bash
curl http://127.0.0.1:8000/v1/models | jq '.data[].id'
curl http://127.0.0.1:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"deepseek-v4-flash-0731","messages":[{"role":"user","content":"hi"}]}'
```

## Stopping & restarting

llmodem is a **single foreground process** — the Textual TUI and the proxy run
in one process, and quitting the TUI (`q` → `y`, or `Ctrl+C`) stops the proxy
listener on `127.0.0.1:8000` too. There is **no separate daemon** to stop or
reconnect to.

- **Stop cleanly:** in the TUI press `q`, then `y` (confirm).
- **Stop a backgrounded / detached instance:** it is still just a process, so
  free the proxy port and kill it:
  ```
  lsof -ti:8000 | xargs kill      # frees the proxy port
  pkill -f "python -m llmodem"
  ```
- **Restart / re-point clients:** run `./run.sh` again. Your endpoints and
  settings are persisted in `config.json`, and clients just point at
  `http://127.0.0.1:8000/v1` again. There is no running service to reconnect
  to — you always start a fresh instance.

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

## Config

`~/quantenland.ai/llmodem/config.json` — edit directly if you prefer. To
change the proxy port, set `proxy.port`. Point your apps at whatever port you
configure here.

## Files

```
llmodem-dev/
  llmodem/
    app.py        TUI (Textual) + modal menus
    proxy.py      OpenAI proxy (own thread + loop), routing + fallback
    checker.py    background availability / model / metrics engine
    endpoints.py  config + endpoint registry + URL normalisation
    stats.py      access log + request counters
    metrics.py    prometheus /metrics scraper
  tests/          pytest suite (ephemeral ports)
  seed_config.py  seed config with known endpoints
  smoke.py        optional headless routing smoke
  docs/           ARCHITECTURE, API, MODULES, DEVELOPMENT
```
