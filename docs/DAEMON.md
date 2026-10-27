# llmodem daemon and control plane

llmodem now runs as two processes:

- **`llmodem daemon`** — headless service owning the proxy listener, checker,
  stats, config writes, logs, the local management API, and the browser UI/BFF.
- **`llmodem tui`** — Textual UI that attaches to the daemon over the
  management API. Quitting the TUI does **not** stop the proxy.

The web UI is served by the same daemon on a separate listener and uses a
session-protected BFF. See `docs/WEBUI.md`.

## CLI

```bash
# Start a detached daemon (if one is not already healthy) and print its URLs.
llmodem start

# Attach the TUI to the running daemon (auto-starts one if needed).
llmodem tui

# Attach without auto-starting; fails if no daemon is healthy.
llmodem tui --no-start

# Historical single-process mode (TUI + proxy in one process; proxy stops
# when the TUI exits). Useful for debugging/tests.
llmodem tui --embedded

# Run the daemon in the foreground (Docker/systemd/tests).
llmodem daemon

# Show health/URLs.
llmodem status

# Graceful shutdown.
llmodem stop
```

`python -m llmodem` is equivalent to `llmodem tui` (auto-start). The old
single-process behaviour is still available programmatically through
`LlmodemApp(registry)` / `LocalBackend`, and is what the existing pytest suite
uses; the default user path is daemon-backed.

## Files

Under `LLMODEM_DIR` (default: the project root, override for Docker/containers):

- `config.json` — endpoints and settings; written only by the daemon.
- `llmodem-daemon.json` — PID/liveness file with proxy, management, and web URLs.
- `llmodem-daemon.log` — detached-daemon stdout/stderr.

The daemon log buffer is also exposed over the management API so the TUI's
debug panel can show daemon-side errors without tailing the file.

## Config

```json
{
  "proxy": {"host": "0.0.0.0", "port": 8000},
  "management": {
    "host": "127.0.0.1",
    "port": 8765,
    "token": "",
    "require_token": false
  },
  "web": {
    "host": "127.0.0.1",
    "port": 8080,
    "token": "",
    "require_token": false,
    "session_secret": "",
    "secure_cookie": false
  }
}
```

- The management listener defaults to **loopback**. Bind it to `0.0.0.0` only
  when a token is configured (the Docker setup does this; the web UI uses its
  own separate listener/token).
- If `require_token` is true and `token` is empty, management requests fail
  closed with `401`.
- `/api/v1/health` is never token-gated so liveness checks and auto-start
  probes work.
- `proxy.port`, `management.port`, and `web.port` must all differ.

Environment overrides (applied after config, including when no config exists):
`LLMODEM_PROXY_HOST/PORT/TOKEN/REQUIRE_TOKEN` and
`LLMODEM_MANAGEMENT_HOST/PORT/TOKEN/REQUIRE_TOKEN`. This is how the Docker image
sets `/data`, `0.0.0.0` binds and token enforcement. See `docs/DOCKER.md`.

## Management API

All routes are under `/api/v1`. Requests/responses are JSON. Authentication is
`Authorization: Bearer <management token>` (or `X-Api-Token`) when enforcement
is enabled. The browser UI does not use this API directly; it uses the
`/ui/api` BFF documented in `docs/WEBUI.md`.

| method | path | purpose |
|---|---|---|
| GET | `/health` | liveness, version, pid, proxy/management/web URLs (ungated) |
| GET | `/state` | registry snapshot (config + runtime), stats, recent access summaries |
| GET | `/endpoints` | endpoint list with runtime state |
| POST | `/endpoints` | add endpoint (`name`, `url`, `api_key`, `scrape_metrics`, `service`) |
| PATCH | `/endpoints/{id}` | edit endpoint / enable / disable / service |
| DELETE | `/endpoints/{id}` | remove endpoint |
| POST | `/endpoints/{id}/move` | reorder endpoint (`delta`: -1/+1) |
| POST | `/models/move` | reorder a model (`model`, `delta`) |
| POST | `/default-model` | set default model (`model`) |
| PATCH | `/settings` | routing/security/audio settings (applied live) |
| POST | `/check` | immediate probe of every enabled endpoint |
| GET | `/access?limit=N` | recent access records (summaries; `detail=1` for full) |
| GET | `/access/{id}` | one record with full prompt/reply |
| GET | `/logs?after=seq&limit=N` | daemon log entries since a sequence number |
| POST | `/shutdown` | graceful daemon shutdown |

`/state` returns `{health, registry, stats}`. `stats.access` contains summaries
by default; the TUI fetches `/access/{id}` when the user opens the inspect
dialog. This keeps the 2 s polling loop cheap even with large prompts.

## Security notes

- The management API can read API keys and mutate the whole configuration.
  Keep it on loopback unless you have a token and a trusted network.
- Proxy, management, and web token enforcement are independent settings.
- The web UI uses signed session cookies + CSRF and never exposes the
  management token to the browser.
- TLS is not implemented on either listener yet; terminate TLS in a reverse
  proxy for remote access.
