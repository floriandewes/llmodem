# llmodem

llmodem is a local switch and router for OpenAI-compatible model servers. Point your tools at one address (`http://127.0.0.1:8000/v1`); llmodem checks backend health, tracks load and parked status, and routes each request to an online backend that serves that model.

Control it through the **web UI** at [http://127.0.0.1:8080/](http://127.0.0.1:8080/) or the **terminal UI** (`llmodem tui`). Closing the browser or quitting the TUI leaves the background daemon and proxy running.

- Web UI — [guide](docs/web.md)
- Terminal — [guide](docs/terminal.md)
- Docker — [guide](docs/docker.md)

## Quickstart

### 1. Install and start

Requires Python 3.11 or newer:

```bash
git clone https://github.com/floriandewes/llmodem.git
cd llmodem
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e .
.venv/bin/llmodem start
```

- **Proxy:** `http://127.0.0.1:8000/v1`
- **Web UI:** [http://127.0.0.1:8080/](http://127.0.0.1:8080/)
- **Terminal UI:** `.venv/bin/llmodem tui` (or `./run.sh`, which starts the daemon if needed)

```bash
.venv/bin/llmodem status    # URLs, PID, and health
.venv/bin/llmodem stop      # stop the background daemon
```

### 2. Essential keyboard commands (TUI)

| Key | Where | Action |
| --- | --- | --- |
| `Tab` / `Shift+Tab` | Anywhere | Switch between Endpoints, Models, and Access panes |
| `↑` / `↓` | Anywhere | Move selection up / down inside the active pane |
| `n` | Anywhere | Add endpoint(s) (`host:port` or port range `host:start-end`, e.g. `10.10.1.101:8888-8899`) |
| `e` or `Enter` | Endpoints | Edit the selected endpoint (press `Enter` in a text input to save) |
| `Space` | Endpoints | Enable / disable the selected endpoint |
| `m` | Models | Set the highlighted model as default, or clear it if already default |
| `p` | Models | Park the selected model (`POST /admin/park`; stays listed) |
| `d` | Models | Enable / disable the highlighted model without deleting it |
| `r` | Anywhere | Probe all enabled endpoints now |
| `c` | Anywhere | Open the built-in chat window (pre-selects highlighted model) |
| `s` | Anywhere | Open settings (fallback policy, proxy token, audio limits, timeouts) |
| `h` | Anywhere | Show full keyboard reference |
| `q` → `y` | Anywhere | Close only the TUI (daemon keeps running) |
| `q` → `,` | Anywhere | Quit both the TUI and the background daemon |

See [Terminal guide](docs/terminal.md) for the complete key list (`+`/`-`, `x`, `i`, `l`, `Ctrl+P`).

## How routing and status work

Set your clients' OpenAI base URL to `http://127.0.0.1:8000/v1`. Chat, completions, embeddings, image generation, and speech-to-text (`/v1/audio/*`) all route through that listener.

- **Endpoint selection:** llmodem picks an online enabled backend serving the requested model, preferring the lowest load (queue / running count) and then endpoint priority order. On a 5xx or transport failure, it tries the next eligible online backend. Offline endpoints are skipped.
- **Endpoints window:** shows `UP` or `DOWN` for enabled probed hosts (`disabled` when off, `checking…` before the first probe). When **Name** is left blank, llmodem auto-probes it from the model name if the endpoint serves a single model (showing `—` until resolved).
- **Models window:** lists discovered models as `model | service | ctx | state | endpoints | default`. Context size (`ctx`) and extra `/v1/models` metadata (`max_model_len`, `context_length`, `meta`, etc.) are preserved from each backend's `/v1/models` (and llama.cpp `/props`) and forwarded on `GET /v1/models`. State is `active` when an online endpoint serves it, `parked` (or `parked (k/n)`) when TensorFold ranks are shed, `offline` when its endpoints are down, or `disabled` when toggled off with `d`.
- **Spark rank-park & resident polling:** pressing `p` (or **Park** in the web UI) sends `POST /admin/park` with the endpoint's **Park token** (or `TF_PARK_TOKEN` fallback). Resident status is polled via `GET /admin/resident` (falling back to `/v1/metrics`) every 3 s (`LLMODEM_PARK_CHECK_INTERVAL`). Requests hitting a parked Spark (`503` on ports `8888`–`8891`) wait up to 600 s for reload rather than switching models.
- **Fallback & timeouts (Settings):** choose whether missing models return HTTP 404 or fall back to the configured **default** model (if no default is set, only the requested model is served). Slow cold prefills retry once on the same host before falling back.
- **Config location:** persisted in `config.json` in the repo root (gitignored), or under `$LLMODEM_DIR` when set. Manage it from the web UI or the TUI.
