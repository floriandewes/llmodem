# llmodem in Docker

The container runs the **headless daemon** (`llmodem daemon`) in the
foreground. It owns the OpenAI-compatible proxy, checker, config, stats and the
local management API. Textual is not installed in the runtime image; the web UI
(Step 3) will use the same management API.

## Build and run

```bash
docker build -t llmodem .
docker run --rm \
  -p 8000:8000 \
  -p 8765:8765 \
  -v llmodem-data:/data \
  llmodem
```

Or with Compose:

```bash
docker compose up --build
```

The first start creates no config file until something is saved; defaults plus
environment overrides are used. Add endpoints through the management API (the
TUI can attach from the host with `llmodem tui --no-start` if it can reach the
published management port and has the token), or mount an existing
`config.json` at `/data/config.json`.

## Ports and health

- `8000/tcp` — OpenAI-compatible proxy (`/v1`, `/health`).
- `8765/tcp` — management/control API (`/api/v1`).
- The image `HEALTHCHECK` runs `llmodem status`, which probes
  `/api/v1/health`. `/api/v1/health` is intentionally ungated so liveness
  checks work even when a management token is required.
- `STOPSIGNAL SIGTERM` is handled by the daemon for a clean shutdown.

If you change `LLMODEM_PROXY_PORT` or `LLMODEM_MANAGEMENT_PORT`, publish the
matching host ports.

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
docker run --rm -p 8000:8000 -p 8765:8765 \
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

The image defaults to:

```text
LLMODEM_DIR=/data
LLMODEM_PROXY_HOST=0.0.0.0
LLMODEM_PROXY_PORT=8000
LLMODEM_MANAGEMENT_HOST=0.0.0.0
LLMODEM_MANAGEMENT_PORT=8765
```

`LLMODEM_MANAGEMENT_HOST=0.0.0.0` makes the control API reachable from the
host. **Set a token** when exposing it beyond a trusted local machine:

```bash
docker run --rm \
  -p 8000:8000 -p 8765:8765 \
  -v llmodem-data:/data \
  -e LLMODEM_MANAGEMENT_TOKEN=change-me \
  -e LLMODEM_MANAGEMENT_REQUIRE_TOKEN=1 \
  llmodem
```

Proxy-token and management-token enforcement are independent. When
`LLMODEM_*_REQUIRE_TOKEN=1` is set with an empty token, requests fail closed
with `401` (health remains open).

Environment overrides are applied in memory; if the daemon later saves
config (e.g. after an endpoint edit), the effective values are persisted into
`config.json`. Keep deployment values in your container environment or
Compose file as the source of truth.

## Smoke test

`scripts/docker-smoke.sh` builds the image, starts a container on ephemeral
host ports, waits for `/api/v1/health`, checks `/health` and `/v1/models`, then
removes the container and volume. It is safe for CI and does not require an
existing llmodem config:

```bash
./scripts/docker-smoke.sh
```

## Notes / limitations

- The image does not include the Textual UI; run `llmodem tui` on the host and
  point it at the published management port. The future web UI will be served
  from the management/control plane.
- TLS is not terminated by llmodem. Put it behind a reverse proxy for remote
  access.
- The management API can read API keys and mutate config; do not expose it
  without a token.
- The proxy forwards only a narrow set of headers (see `docs/API.md`).
