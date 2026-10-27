# llmodem web UI

The daemon serves a browser UI on a separate listener (default
`http://127.0.0.1:8080/`). It uses **Pico CSS** (MIT) and vanilla ES modules;
there is no Node build step, no CDN, and no external asset dependency.

## What it can do

The web UI covers the same control-plane actions as the TUI:

- Dashboard: proxy/management/web URLs, uptime, endpoint status, model count,
  request counters, recent access.
- Endpoints: add/edit/delete, enable/disable, reorder, service declaration,
  API key, Prometheus scrape toggle.
- Models: list models and serving endpoints, set default, reorder.
- Settings: unavailable-model policy, proxy token/enforcement, audio body cap
  and concurrency, web token/enforcement, secure-cookie flag.
- Access: recent records and full prompt/reply inspection.
- Logs: daemon/TUI log stream.
- Chat: model picker and streaming chat through the proxy.

Closing the browser does not affect the daemon, proxy, or checker.

## Authentication and sessions

- The browser logs in with the **web token** (`web.token`), separate from the
  proxy and management tokens.
- On success the server sets a signed, `HttpOnly`, `SameSite=Strict` session
  cookie. Set `web.secure_cookie`/`LLMODEM_WEB_SECURE_COOKIE=1` when serving
  over HTTPS.
- The session payload includes a token fingerprint, so changing `web.token`
  invalidates existing sessions.
- Every mutating `/ui/api` request requires the `X-CSRF-Token` header returned
  by `/ui/api/login` or `/ui/api/session`.
- Login attempts are rate-limited per client in memory.
- The browser never receives the management API token. The web BFF calls the
  shared `ControlService` directly inside the daemon.

If `web.require_token` is false, the UI is open on its listener (default
loopback). For LAN/Docker exposure, set a token.

## Browser API (BFF)

All routes are under `/ui/api` and use JSON. Mutations require the CSRF header.

| method | path | purpose |
|---|---|---|
| GET | `/ui/health` | ungated web liveness |
| GET | `/ui/api/session` | session state + CSRF token |
| POST | `/ui/api/login` | `{token}` -> session cookie + CSRF token |
| POST | `/ui/api/logout` | clear session |
| GET | `/ui/api/state` | health + registry snapshot + stats/access summaries |
| GET | `/ui/api/endpoints` | endpoint list |
| POST | `/ui/api/endpoints` | add endpoint |
| PATCH | `/ui/api/endpoints/{id}` | edit/enable/disable/service |
| DELETE | `/ui/api/endpoints/{id}` | delete endpoint |
| POST | `/ui/api/endpoints/{id}/move` | reorder endpoint |
| POST | `/ui/api/models/move` | reorder model |
| POST | `/ui/api/default-model` | set default model |
| PATCH | `/ui/api/settings` | update settings |
| POST | `/ui/api/check` | immediate probe |
| GET | `/ui/api/access` | recent access summaries |
| GET | `/ui/api/access/{id}` | full access detail |
| GET | `/ui/api/logs` | daemon logs after a sequence number |
| POST | `/ui/api/chat` | streaming chat through the proxy |

The management API (`/api/v1`) remains available for the TUI and automation.

## Configuration

```json
"web": {
  "host": "127.0.0.1",
  "port": 8080,
  "token": "",
  "require_token": false,
  "session_secret": "",
  "secure_cookie": false
}
```

Environment overrides:

- `LLMODEM_WEB_HOST`
- `LLMODEM_WEB_PORT`
- `LLMODEM_WEB_TOKEN`
- `LLMODEM_WEB_REQUIRE_TOKEN`
- `LLMODEM_WEB_SESSION_SECRET`
- `LLMODEM_WEB_SECURE_COOKIE`

`session_secret` is generated and persisted if empty. Proxy, management, and
web ports must all differ; the daemon refuses to start otherwise.

## Docker

The image exposes the web UI on `8080` and sets `LLMODEM_WEB_HOST=0.0.0.0`.
For a reachable-but-protected deployment:

```bash
docker run --rm \
  -p 8000:8000 -p 8080:8080 \
  -v llmodem-data:/data \
  -e LLMODEM_WEB_TOKEN=change-me \
  -e LLMODEM_WEB_REQUIRE_TOKEN=1 \
  llmodem
```

Then open `http://<host>:8080/`. The management port (`8765`) does not need to
be published for the web UI; publish it only if the TUI/automation must attach
from outside the container.

## Security notes

- TLS is not terminated by llmodem. Put the web listener behind a reverse
  proxy for HTTPS and enable `secure_cookie`.
- Do not expose the web UI without a token outside a trusted network.
- The web UI sends security headers (CSP, `nosniff`, frame denial,
  no-referrer).
- Static assets are served from the installed package; the Docker build
  includes them in the wheel.

## Tests

`tests/test_web.py` covers static assets/security headers, login/session/CSRF,
endpoint CRUD, settings, probing, logout, open-mode sessions, and streaming
chat through a mock proxy upstream. `tests/test_daemon.py` verifies the daemon
serves the web UI, and `scripts/docker-smoke.sh` checks the container web
health/login path.
