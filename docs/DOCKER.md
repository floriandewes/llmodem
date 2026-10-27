# llmodem in Docker

The container runs the **headless daemon** (`llmodem daemon`) in the
foreground. It owns the OpenAI-compatible proxy, checker, config, stats, the
local management API, and the browser UI/BFF. Textual is not installed in the
runtime image; use the web UI or attach a TUI from the host.

## Build and run

```bash
docker build -t llmodem .
docker run --rm \
  -p 8000:8000 \
  -p 8080:8080 \
  -p 8765:8765 \
  -v llmodem-data:/data \
  llmodem
```

Or with Compose:

```bash
docker compose up --build
```

The first start creates `/data/config.json` (defaults plus environment
overrides, including a generated web session secret). Add endpoints through
the web UI, the management API, or mount an existing `config.json` at
`/data/config.json`.

## Ports and health

- `8000/tcp` — OpenAI-compatible proxy (`/v1`, `/health`).
- `8080/tcp` — browser UI/BFF (`/`, `/ui/api`).
- `8765/tcp` — management/control API (`/api/v1`); only needed externally for
  the TUI/automation. The web UI calls the shared control service directly.
- The image `HEALTHCHECK` runs `llmodem status`, which probes
  `/api/v1/health`. `/api/v1/health` and `/ui/health` are intentionally
  ungated so liveness checks work even when tokens are required.
- `STOPSIGNAL SIGTERM` is handled by the daemon for a clean shutdown.

If you change `LLMODEM_PROXY_PORT`, `LLMODEM_MANAGEMENT_PORT`, or
`LLMODEM_WEB_PORT`, publish the matching host ports.

## Config volume and permissions

`LLMODEM_DIR=/data` is the only writable location in the image. It holds:

- `config.json` — endpoints/settings (written only by the daemon).
- `llmodem-daemon.json` — PID/liveness file.
- `llmodem-daemon.log` — present when the daemon is run detached; in the
  container, foreground logs also go to stdout (`docker logs`).

The process runs as **UID/GID 10001** (`llmodem`). A named volume inherits the
image's `/data` ownership. For a bind mount, make the directory writable by
10001:

```bash
mkdir -p ./llmodem-data
sudo chown -R 10001:10001 ./llmodem-data
docker run --rm -p 8000:8000 -p 8080:8080 -p 8765:8765 \
  -v "$PWD/llmodem-data:/data" llmodem
```

## Environment overrides

Environment values take precedence over `config.json` and built-in defaults:

| variable | purpose |
|---|---|
| `LLMODEM_DIR` | config/runtime directory (set to `/data` in the image) |
| `LLMODEM_PROXY_HOST` / `LLMODEM_PROXY_PORT` | proxy bind address/port |
| `LLMODEM_PROXY_TOKEN` / `LLMODEM_PROXY_REQUIRE_TOKEN` | proxy access token + enforcement |
| `LLMODEM_MANAGEMENT_HOST` / `LLMODEM_MANAGEMENT_PORT` | control-plane bind/port |
| `LLMODEM_MANAGEMENT_TOKEN` / `LLMODEM_MANAGEMENT_REQUIRE_TOKEN` | control-plane token + enforcement |
| `LLMODEM_WEB_HOST` / `LLMODEM_WEB_PORT` | browser UI bind/port |
| `LLMODEM_WEB_TOKEN` / `LLMODEM_WEB_REQUIRE_TOKEN` | browser login token + enforcement |
| `LLMODEM_WEB_SESSION_SECRET` / `LLMODEM_WEB_SECURE_COOKIE` | session signing / HTTPS cookie flag |

The image defaults to:

```text
LLMODEM_DIR=/data
LLMODEM_PROXY_HOST=0.0.0.0
LLMODEM_PROXY_PORT=8000
LLMODEM_MANAGEMENT_HOST=0.0.0.0
LLMODEM_MANAGEMENT_PORT=8765
LLMODEM_WEB_HOST=0.0.0.0
LLMODEM_WEB_PORT=8080
```

`LLMODEM_MANAGEMENT_HOST=0.0.0.0` makes the control API reachable from the
host; `LLMODEM_WEB_HOST=0.0.0.0` makes the browser UI reachable. **Set tokens**
when exposing them beyond a trusted local machine:

```bash
docker run --rm \
  -p 8000:8000 -p 8080:8080 -p 8765:8765 \
  -v llmodem-data:/data \
  -e LLMODEM_MANAGEMENT_TOKEN=change-me \
  -e LLMODEM_MANAGEMENT_REQUIRE_TOKEN=1 \
  -e LLMODEM_WEB_TOKEN=change-me-too \
  -e LLMODEM_WEB_REQUIRE_TOKEN=1 \
  llmodem
```

Proxy, management, and web token enforcement are independent. When
`LLMODEM_*_REQUIRE_TOKEN=1` is set with an empty token, requests/login fail
closed (health remains open).

Environment overrides are applied in memory; if the daemon later saves
config (e.g. after an endpoint edit), the effective values are persisted into
`config.json`. Keep deployment values in your container environment or
Compose file as the source of truth.

## Smoke test

`scripts/docker-smoke.sh` builds the image, starts a container on ephemeral
host ports, waits for `/api/v1/health`, checks the proxy health/models, then
checks `/ui/health`, the static index, web login, and web state before removing
the container and volume. It is safe for CI and does not require an existing
llmodem config:

```bash
./scripts/docker-smoke.sh
```

## Notes / limitations

- The image does not include the Textual UI; use the web UI at `:8080`, or
  run `llmodem tui` on the host and point it at the published management port.
- TLS is not terminated by llmodem. Put it behind a reverse proxy for remote
  access and set `LLMODEM_WEB_SECURE_COOKIE=1`.
- The management API and web UI can read API keys and mutate config; do not
  expose them without tokens.
- The proxy forwards only a narrow set of headers (see `docs/API.md`).
