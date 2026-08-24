# llmodem — transparent OpenAI-compatible endpoint switch + router

Multi-endpoint management, routing and monitoring for your changing LLM
infrastructure. Runs a **local OpenAI-compatible proxy** that your other tools
point at (default `http://127.0.0.1:8000/v1`) and a **Textual TUI** to manage
it.

## What it does

- **Transparent proxy**: point any tool at `http://127.0.0.1:8000/v1`.
  llmodem routes the request to the highest-priority available endpoint that
  serves the requested model and rewrites model names in both directions.
- **Fallback**: if a requested model isn't available, behaviour is chosen in
  Settings (`s`): silent fallback, fallback with an agent-visible notice, or
  HTTP 404. Down endpoints never receive traffic — also configurable
  (503 / chat notice / reroute to default). See `docs/PROPOSED_FIXES.md`.
- **Background engine**: constantly checks endpoint availability, discovers
  available models, guesses capabilities (vision / embedding / image / audio
  from model names), and scrapes Prometheus `/metrics` where available
  (vLLM tokens/s, queue length, running requests, GPU utilisation).
- **TUI (Textual)**: coloured status table, add/remove/rename endpoints,
  move endpoints up/down the priority order, pick the default model, live
  stats + access log.
- **In-TUI debug log**: application log/error output is captured into a
  collapsible window at the bottom of the screen (`l` to collapse/expand)
  instead of printing over the top of the terminal — so it no longer corrupts
  the display. Messages are only shown while the window is open (a bounded
  history is kept and shown again on re-open).
- **URL autocomplete / normalisation**: typing `10.10.1.11:8000` becomes
  `http://10.10.1.11:8000/v1`.

## Install & run

```bash
cd ~/quantenland.ai/llmodem
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python textual aiohttp httpx
.venv/bin/python seed_config.py        # optional: seed with known endpoints
.venv/bin/python -m llmodem            # start TUI + proxy
```

In another terminal, test the proxy:

```bash
curl http://127.0.0.1:8000/v1/models | jq '.data[].id'
curl http://127.0.0.1:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"deepseek-v4-flash-0731","messages":[{"role":"user","content":"hi"}]}'
```

## Keys (TUI)

Navigation uses the **cursor keys only**, and the same set of keys applies in
every window (ENDPOINTS / MODELS / STATS-ACCESS / DEBUG LOG). ↑/↓ move the
selection, ←/→ switch windows. All four windows share one identical legend.

| Key         | Action                        |
|-------------|-------------------------------|
| `←` / `→`   | previous / next window        |
| `↑` / `↓`   | move selection up / down      |
| `n`         | add endpoint                  |
| `e`         | edit / rename selected        |
| `x`         | delete selected               |
| `m`         | set default model             |
| `s`         | settings                      |
| `c`         | open chat window              |
| `space`     | enable / disable selected     |
| `r`         | trigger check cycle           |
| `l`         | collapse / expand debug log   |
| `q`         | quit (asks for confirmation)  |

Enter also edits the selected endpoint, but that's intuitive so it's kept off
the legend. Confirmation popups (delete and quit) are keyboard-only — no
buttons: `y` = yes, `n` / `enter` / `esc` = no, so `enter` on a popup never
triggers the destructive/quit action by accident.

`c` opens a small chat window for quick chit-chat that talks to the LLM through
the local proxy (so traffic is routed/fallbacked and appears in the access
table). The `q` quit key asks "Quit llmodem?" and a stray `q` (or `enter`) won't
tear the app down; confirm with `y`.

## Config

`~/quantenland.ai/llmodem/config.json` — edit directly if you prefer. To
change the proxy port, set `proxy.port`. Point your apps at whatever port you
configure here.

## Files

```
llmodem/
  llmodem/
    app.py        TUI (Textual) + modal menus
    proxy.py      transparent OpenAI proxy, routing + fallback
    checker.py    background availability / model / metrics engine
    endpoints.py  config + endpoint registry + URL normalisation
    stats.py      access log + request counters
    metrics.py    prometheus /metrics scraper
  seed_config.py  seed config with known endpoints
  config.json     (generated)
```
