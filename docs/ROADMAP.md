# llmodem roadmap — daemon split, Docker, web UI

**Status:** Step 1 (daemon/TUI split) and Step 2 (Docker distribution) are
implemented in this tree. Step 3 (web UI) is planned but not yet started.

This is the working plan for turning llmodem from a single-process TUI+proxy
into a service that can run headless, in Docker, and be configured from a web
browser.

The work is deliberately split into three steps. Each step must leave the tree
runnable and tested before the next starts.

---

## Super-plan (three steps)

### Step 1 — Split the TUI and the proxy into separate processes

**Goal:** the proxy/checker/config owner becomes a daemon; the Textual TUI
becomes a client of that daemon. Quitting the TUI no longer stops the proxy.

- Daemon process owns `Registry`, `Checker`, `Proxy`, `Stats`, config writes,
  runtime state, logs, PID/liveness information.
- TUI process owns only rendering and input. It reads a snapshot from the
  daemon and sends commands over a local management API.
- Add a versioned local management API (JSON over HTTP on loopback) for
  state, endpoint CRUD, ordering, settings, probes, access records, logs and
  shutdown.
- Add CLI lifecycle commands (`tui`, `daemon`, `start`, `stop`, `status`) and
  auto-start of the daemon from the TUI when it is not running.
- Keep an in-process "embedded" backend for the existing pytest suite and for
  a `--embedded` debugging mode, but the default user path is daemon-backed.
- Add tests for daemon lifecycle, management API, remote TUI, and the fact that
  TUI quit leaves the proxy running.

**Prerequisite for later steps:** this creates the control plane that the web
UI will reuse and removes the assumption that the proxy only lives while a
terminal is open.

### Step 2 — Docker-compatible distribution

**Goal:** `docker run` llmodem with a persistent config volume, no TUI required,
and a clean shutdown/liveness story.

- Headless entrypoint that runs the daemon in the foreground.
- Non-root image, pinned Python base, no build tooling in the runtime layer.
- Config at a stable volume path (`LLMODEM_DIR=/data`), no project-root
  assumption; documented bind mount and permissions.
- Expose the proxy port and the management port; add a container `HEALTHCHECK`
  against the daemon health endpoint.
- Environment/config precedence documented (`LLMODEM_DIR`, proxy/management
  bind/port/token).
- `docker-compose.yml` example, `.dockerignore`, image docs, and CI-friendly
  smoke test (build + run + curl `/health`).
- Decide whether Textual is an optional dependency for the runtime image; the
  daemon must not need a terminal.

### Step 3 — Web interface

**Goal:** configure and monitor llmodem from a browser with the same capability
as the TUI.

- Serve the web UI from the daemon (or a companion web process in the same
  container) using the Step 1 management API.
- Views: endpoints (add/edit/delete/enable/reorder), models/default/order,
  settings (routing, security, audio), live endpoint status/metrics, access log
  and record inspection, probe-now, logs, and a chat panel.
- Authentication: management token, secure cookie/session for the browser,
  CSRF protection for mutating requests, and no token leakage in URLs.
- Responsive/accessible layout; explicit confirmation for destructive actions.
- Tests: API contract tests, browser smoke tests (headless), auth/CSRF tests.
- Docker image serves the web UI on the management port; document TLS
  termination/reverse-proxy deployment.

---

## Step 1 — detailed implementation plan

### 1.1 Target process model

```
llmodem daemon (one OS process, headless)
  ├─ Registry / config.json owner (single writer)
  ├─ Checker (asyncio tasks)
  ├─ Proxy listener (dedicated thread + event loop, existing behaviour)
  ├─ Stats / access ring buffer
  ├─ management API server (aiohttp, loopback by default)
  └─ PID/liveness file + daemon log buffer

llmodem tui (separate OS process)
  └─ Textual app -> ControlClient -> management API
```

The daemon must be able to run without Textual/terminal access. The TUI must be
able to attach to an already-running daemon and must not own the proxy or
checker lifecycle.

### 1.2 Config and runtime files

- Extend `config.json` with a `management` section:
  - `host` (default `127.0.0.1`), `port` (default `8765`), `token`,
    `require_token`.
- Add a daemon PID/liveness JSON file under `LLMODEM_DIR`
  (`llmodem-daemon.json`) containing pid, version, config path, management
  URL, proxy URL and start time. Written atomically, removed on clean exit.
- Daemon log: append to `LLMODEM_DIR/llmodem-daemon.log` when detached; stdout
  when run in the foreground. Keep a bounded in-memory log buffer with sequence
  numbers for the TUI/web log panel.
- Keep `LLMODEM_DIR` as the override; no new absolute paths.

### 1.3 Management API (local control plane)

Versioned JSON API under `/api/v1`, bound to loopback by default, optional
bearer token. Endpoints:

- `GET /health` — liveness/version/pid/proxy+management URLs (ungated).
- `GET /state` — registry snapshot (persisted + runtime endpoint state),
  stats, recent access records (summary by default).
- `GET /endpoints`, `POST /endpoints`, `PATCH /endpoints/{id}`,
  `DELETE /endpoints/{id}`, `POST /endpoints/{id}/move`.
- `POST /models/move`, `POST /default-model`.
- `PATCH /settings` — routing/security/audio settings, applied live.
- `POST /check` — immediate probe of every enabled endpoint.
- `GET /access?limit=N`, `GET /access/{id}` — summary + detail (prompt/reply).
- `GET /logs?after=seq&limit=N` — daemon log entries.
- `POST /shutdown` — graceful daemon stop.

All mutations validate input, persist atomically, and reconcile checker tasks.
Errors return OpenAI-independent JSON `{error: {message, code}}` with a sensible
HTTP status.

### 1.4 TUI refactor

- Introduce a backend abstraction:
  - `LocalBackend` wraps the current `Registry`/`Checker`/`Proxy`/`Stats`
    in-process (kept for tests and `--embedded`).
  - `DaemonBackend` talks to the management API, refreshes snapshots, sends
    commands, fetches access detail/logs.
- Replace direct registry mutations and direct `checker`/`proxy` calls in the
  TUI with backend methods.
- The TUI's refresh loop pulls a snapshot from the daemon. The debug log panel
  shows both local TUI log records and daemon log records.
- `r` calls the daemon's immediate-probe endpoint.
- Inspect fetches full record detail by id.
- TUI quit stops only the TUI; it does not stop the daemon.

### 1.5 CLI and lifecycle

- `python -m llmodem` / `llmodem` — ensure daemon is running, then start TUI.
- `llmodem tui [--no-start]` — attach to an existing daemon or auto-start one.
- `llmodem daemon --foreground` — run the daemon in the foreground (Docker,
  systemd, tests).
- `llmodem start` — start a detached daemon and wait for health.
- `llmodem stop` — request graceful shutdown, fall back to PID signal.
- `llmodem status` — print daemon health and proxy/management URLs.
- Auto-start spawns a detached process with stdout/stderr redirected to the
  daemon log, `start_new_session=True`, then waits for `/health`.

### 1.6 Security and failure handling

- Management API defaults to `127.0.0.1`; optional bearer token, fail closed
  when enforcement is on and no token is set.
- Management and proxy ports must differ; validate at startup.
- Stale PID files are detected and replaced.
- If the management port is already served by another llmodem daemon, attach
  instead of spawning a second one.
- Daemon handles SIGTERM/SIGINT: stop management server, checker, proxy, remove
  PID file, close logs.
- TUI surfaces daemon-unavailable errors instead of silently showing stale
  data.

### 1.7 Tests and acceptance criteria

Tests to add/update:

- Management API: auth, state snapshot, endpoint CRUD, ordering, settings,
  check-now, access detail, logs, shutdown.
- Daemon lifecycle: start in foreground, health, clean SIGTERM, PID file
  creation/removal, stale PID handling.
- Remote TUI: attaches to a daemon, sees endpoints/models, performs an
  add/edit/delete, runs a probe, reads access records/logs.
- Split guarantee: quitting the TUI leaves the daemon/proxy answering
  `/health` and `/v1/models`.
- Existing pytest suite still passes through `LocalBackend`.

Acceptance criteria for Step 1:

- Default `llmodem` path is daemon-backed; TUI has no proxy/checker lifecycle.
- Proxy survives TUI exit and can be managed by a later TUI instance.
- Management API is documented and covered by tests.
- No config corruption from concurrent writers (single daemon writer).
- Version bump + docs updated.

### 1.8 Migration/compatibility

- Existing `config.json` files load unchanged; the new `management` section is
  optional and defaults are applied.
- Existing Python tests that construct `LlmodemApp(registry)` continue to work
  via `LocalBackend`.
- `llmodem.app:main` remains a valid TUI entrypoint; `llmodem.cli:main` becomes
  the primary console script.

### 1.9 Risks / follow-ups

- Long-running `check now` over the management API can exceed a short client
  timeout; the TUI uses a longer timeout and reports failures.
- Snapshot polling every 2 s must not become expensive with large access
  records; state returns summaries and detail is fetched on demand.
- Management API auth for Docker/web is intentionally minimal in Step 1; Step 3
  adds browser sessions/CSRF and TLS guidance.
