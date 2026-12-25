# Terminal

The terminal controls the same service as the [web UI](web.md). Use it when you are already in a shell. A normal install includes it.

## Quickstart

```bash
.venv/bin/llmodem tui            # open the TUI (starts the daemon if needed)
```

1. Press `n` to add an endpoint (for example `10.10.1.11:8000` → `http://10.10.1.11:8000/v1`, or a port range like `10.10.1.101:8888-8899` to spawn one endpoint per port) and press `Enter` inside a text input to save. Leave **Name** blank to auto-probe the model name when an endpoint serves a single model.
2. Press `Tab` to move to **MODELS**, then:
   - `m` to set (or clear) the default model,
   - `p` to park a TensorFold model's ranks (`POST /admin/park`),
   - `d` to temporarily disable or re-enable a model.
3. Press `c` to test chat through the proxy, or `q` to quit (`y` closes only the TUI; `,` stops both the TUI and daemon).

## Commands

```bash
.venv/bin/llmodem start          # run in the background and print the URLs
.venv/bin/llmodem status         # is it up, and where
.venv/bin/llmodem tui            # open the text interface; starts the service if needed
.venv/bin/llmodem tui --no-start # attach only when the service is already running
.venv/bin/llmodem tui --embedded # run proxy + TUI in one process (stopping quits proxy)
.venv/bin/llmodem stop           # shut the daemon down
```

`./run.sh` opens the terminal the same way as `llmodem tui`. By default, `q` → `y` closes only the terminal UI while the daemon, proxy, checker, and web UI keep running; `q` → `,` (comma) or `llmodem stop` shuts the daemon down too. The help screen (`h`) shows the same note.

## Windows

- **ENDPOINTS** — shows `NAME`, `ADDRESS`, `STATUS` (`UP`, `DOWN`, `disabled`, or `checking…`), `LAT`, `MODELS`, and `LOAD` (Prometheus tokens/s, queue, running count, GPU utilization).
- **MODELS** — shows `MODEL`, `SERVICE` (`chat`, `chat (vision)`, `audio`, `embedding`, `image`), `CTX` (discovered context size from backend `/v1/models` or llama.cpp `/props`), `STATE` (`active`, `parked`, `parked (k/n)`, `offline`, or `disabled`), `ENDPOINTS`, and `DEFAULT` (`★`). `offline` and `disabled` rows stay listed in dim gray.
- **STATS / ACCESS** — newest requests at the top; in-flight requests appear immediately in bright white and dim once finished.
- **DEBUG LOG** — collapsible bottom log panel (`l` to toggle).

## Keys

`Tab` and `Shift+Tab` move between Endpoints, Models, and Access. Arrow keys move inside the current pane. `h` lists every key on screen.

| Key | Action |
| --- | --- |
| `Tab` / `Shift+Tab` | switch to next / previous window |
| `↑` / `↓` / `←` / `→` | move selection within the focused window |
| `n` | add an endpoint (or port range `host:start-end`) |
| `e` or `Enter` | edit the selected endpoint (Endpoints pane) |
| `x` | delete the selected endpoint (asks first) |
| `Space` | enable or disable the selected endpoint |
| `+` / `-` | move the selected row up or down (Endpoints or Models pane) |
| `m` | set the highlighted model as default, or clear it if already default (Models pane) |
| `d` | enable or disable the highlighted model without deleting it (Models pane) |
| `p` | park the selected model via `POST /admin/park` (Models pane; model stays listed) |
| `s` | open settings |
| `i` | inspect the selected request (Access pane) |
| `c` | open chat window (pre-selects highlighted model) |
| `h` | show keyboard reference |
| `r` | probe every enabled endpoint now |
| `l` | collapse or expand the debug log |
| `Ctrl+P` | command palette |
| `q` | open quit prompt (`y` closes TUI only; `,` stops TUI + daemon; `n`/`Enter`/`Esc` cancels) |

In the add/edit endpoint form, `10.10.1.11:8000` becomes `http://10.10.1.11:8000/v1`, and a port range like `10.10.1.101:8888-8899` creates one endpoint per port (`8888` through `8899`). Leaving **Name** blank lets llmodem auto-probe the name from the served model whenever an endpoint serves only one model (showing `—` in `NAME` otherwise, while `ADDRESS` always shows `host:port`). **Park token** (optional) sets the per-endpoint `Authorization: Bearer` token for `/admin/park` and `/admin/resident` (falling back to `TF_PARK_TOKEN`). Press `Enter` while focused on any text field (`URL`, `Name`, `API key`, `Park token`) to save.

Settings (`s`) match the web UI: missing-model routing policy, proxy token, audio upload/concurrency limits, and upstream read/whole-request timeouts. See the [web guide](web.md) for details on each setting.
