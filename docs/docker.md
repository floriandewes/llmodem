# Docker

The container runs the llmodem service. Open the web UI on port 8080.

```bash
docker compose up --build
```

Or without Compose:

```bash
docker build -t llmodem .
docker run --rm -p 8000:8000 -p 8080:8080 -v llmodem-data:/data llmodem
```

- **8000** — the proxy, `http://<host>:8000/v1`
- **8080** — the web UI, `http://<host>:8080/`

On first start the container writes `/data/config.json`. Add your servers in the web UI.

The process runs as user 10001. A named volume picks up the right ownership. For a folder on the host:

```bash
mkdir -p ./llmodem-data
sudo chown 10001:10001 ./llmodem-data
docker run --rm -p 8000:8000 -p 8080:8080 \
  -v "$PWD/llmodem-data:/data" llmodem
```

## Tokens

Set these when anyone besides you can reach the ports. The web token is for the browser. The proxy token is for tools calling `/v1`. Each one can be on or off on its own.

```bash
docker run --rm \
  -p 8000:8000 -p 8080:8080 \
  -v llmodem-data:/data \
  -e LLMODEM_WEB_TOKEN=change-me \
  -e LLMODEM_WEB_REQUIRE_TOKEN=1 \
  -e LLMODEM_PROXY_TOKEN=change-me-too \
  -e LLMODEM_PROXY_REQUIRE_TOKEN=1 \
  llmodem
```

For HTTPS, terminate TLS in front of the container and set `LLMODEM_WEB_SECURE_COOKIE=1`.

Publish **8765** only when a terminal on another machine must attach. Set `LLMODEM_MANAGEMENT_TOKEN` and `LLMODEM_MANAGEMENT_REQUIRE_TOKEN=1` when you do. The web UI does not need that port.

`LLMODEM_PROXY_PORT` and `LLMODEM_WEB_PORT` change the ports inside the container. Publish the same numbers on the host. The image already listens on all interfaces.

`LLMODEM_PROXY_SOCK_READ_S` and `LLMODEM_PROXY_TOTAL_S` override the upstream read and whole-request timeouts. Both have a 120 s floor; the defaults are 600 s and 1800 s.

`TF_PARK_TOKEN` sets a default Bearer token for `POST /admin/park` and `GET /admin/resident` when an endpoint does not define its own **Park token**. `LLMODEM_PARK_CHECK_INTERVAL` overrides the resident-state poll interval (default `3.0` s).
