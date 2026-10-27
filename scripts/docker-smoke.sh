#!/usr/bin/env bash
# Build and smoke-test the llmodem container without touching local config.
#
# Usage: ./scripts/docker-smoke.sh
#
# Requires: docker, curl, python3 (for ephemeral port allocation).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IMAGE="${IMAGE:-llmodem:smoke}"
NAME="llmodem-smoke-$$"
VOLUME="llmodem-smoke-data-$$"
TOKEN="smoke-token-$$"

free_port() {
  python3 - <<'PY'
import socket
s = socket.socket()
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
PY
}

PROXY_PORT="$(free_port)"
MGMT_PORT="$(free_port)"
WEB_PORT="$(free_port)"
while [ "$MGMT_PORT" = "$PROXY_PORT" ] || [ "$MGMT_PORT" = "$WEB_PORT" ]; do
  MGMT_PORT="$(free_port)"
done
while [ "$WEB_PORT" = "$PROXY_PORT" ] || [ "$WEB_PORT" = "$MGMT_PORT" ]; do
  WEB_PORT="$(free_port)"
done
COOKIE="$(mktemp)"
INDEX_TMP="$(mktemp)"

cleanup() {
  rm -f "$COOKIE" "$INDEX_TMP"
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker volume rm "$VOLUME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "==> building $IMAGE"
docker build -t "$IMAGE" "$ROOT"

echo "==> starting container ($NAME)"
docker run -d --name "$NAME" \
  -p "${PROXY_PORT}:8000" \
  -p "${MGMT_PORT}:8765" \
  -p "${WEB_PORT}:8080" \
  -v "${VOLUME}:/data" \
  -e LLMODEM_MANAGEMENT_HOST=0.0.0.0 \
  -e LLMODEM_MANAGEMENT_PORT=8765 \
  -e LLMODEM_MANAGEMENT_TOKEN="$TOKEN" \
  -e LLMODEM_MANAGEMENT_REQUIRE_TOKEN=1 \
  -e LLMODEM_WEB_HOST=0.0.0.0 \
  -e LLMODEM_WEB_PORT=8080 \
  -e LLMODEM_WEB_TOKEN="$TOKEN" \
  -e LLMODEM_WEB_REQUIRE_TOKEN=1 \
  "$IMAGE" >/dev/null

echo "==> waiting for management health"
ok=0
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:${MGMT_PORT}/api/v1/health" >/dev/null 2>&1; then
    ok=1
    break
  fi
  sleep 1
done
if [ "$ok" != "1" ]; then
  echo "!! daemon did not become healthy" >&2
  docker logs "$NAME" >&2 || true
  exit 1
fi

echo "==> checking proxy health and models"
curl -fsS "http://127.0.0.1:${PROXY_PORT}/health" >/dev/null
curl -fsS "http://127.0.0.1:${PROXY_PORT}/v1/models" >/dev/null

echo "==> checking gated management state with token"
curl -fsS -H "Authorization: Bearer ${TOKEN}" \
  "http://127.0.0.1:${MGMT_PORT}/api/v1/state" >/dev/null

echo "==> checking web UI health, static index, login and state"
curl -fsS "http://127.0.0.1:${WEB_PORT}/ui/health" >/dev/null
curl -fsS "http://127.0.0.1:${WEB_PORT}/" -o "$INDEX_TMP"
grep -q "llmodem" "$INDEX_TMP"
curl -fsS -c "$COOKIE" -X POST \
  -H "Content-Type: application/json" \
  -d "{\"token\":\"${TOKEN}\"}" \
  "http://127.0.0.1:${WEB_PORT}/ui/api/login" >/dev/null
curl -fsS -b "$COOKIE" \
  "http://127.0.0.1:${WEB_PORT}/ui/api/state" >/dev/null

echo "SMOKE OK: image built, daemon healthy, proxy + management + web UI reachable"
