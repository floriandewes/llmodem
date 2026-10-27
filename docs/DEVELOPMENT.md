# llmodem — Development

Setup, testing, and extension notes for contributors.

---

## Prerequisites

- Python >= 3.11 (project targets 3.14 locally via `uv`).
- `uv` for environment management (or your preferred venv tool).
- Network reachability to your backend endpoints.

## Setup

```bash
cd <your llmodem clone>
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -e '.[tui,test]'
.venv/bin/python seed_config.py   # optional, only first time
.venv/bin/python -m llmodem       # auto-start daemon + TUI
```

or just `./run.sh`.

Daemon/headless development:

```bash
.venv/bin/python -m llmodem daemon       # foreground daemon
.venv/bin/python -m llmodem start        # detached daemon
.venv/bin/python -m llmodem status
.venv/bin/python -m llmodem stop
```

See `docs/DAEMON.md` for the management API and security notes,
`docs/WEBUI.md` for the browser UI/BFF/auth, and `docs/DOCKER.md` for the
container image/env overrides/smoke test.

The web UI is plain static HTML/CSS/JS under `llmodem/webui/`; there is no Node
build step. Pico CSS is vendored (MIT). Edit the files and refresh the browser.

Docker smoke test (requires docker + curl + python3):

```bash
./scripts/docker-smoke.sh
```

## Running the tests

The tests are a **pytest** suite in `tests/`, each spinning up mock aiohttp
upstreams on **ephemeral ports** with an isolated temp config, so they can run
in parallel:

```bash
.venv/bin/python -m pytest tests/                    # full suite
.venv/bin/python -m pytest tests/test_proxy.py       # routing / failover / load
.venv/bin/python -m pytest tests/test_checker.py     # probing / metrics / rate
.venv/bin/python -m pytest tests/test_app.py         # embedded Textual TUI
.venv/bin/python -m pytest tests/test_daemon.py      # daemon API + remote TUI
.venv/bin/python -m pytest tests/test_web.py         # web UI/BFF/auth/chat
.venv/bin/python -m pytest tests/ -n 3               # parallel (pytest-xdist)
```

Tests use Random-allocated ports and per-test temp configs, so they do not
clash and need no shared scratch files.

If `.venv` tooling changes, reinstall deps with the `uv pip install` line above
(plus `pytest` / `pytest-xdist`).

## Extending

### Add a new OpenAI endpoint route

In `proxy.py` `_setup_routes()`:
```python
app.router.add_post("/v1/your/new/path", self._route("your/action"))
```
Routing, rewriting and stats handling are generic; most new routes need nothing
else (there is no static `_CONTENT_TYPES` registry to keep in sync).

### Add a capability heuristic

In `endpoints.py`, add a compiled regex alongside `_VISION_HINTS` etc. and a
branch in `detect_capabilities`. Keep names conservative — false positives
propagate to the UI.

### Change check frequency per endpoint

Per-endpoint `check_interval_s` is read from `Endpoint.extra` (default
`DEFAULT_CHECK_INTERVAL`). Set it per endpoint in `config.json` or via the
`Endpoint` constructor.

### Metrics extraction

Add counters of interest in `metrics.py::_extract` (`want` dict + regex list).
Each entry's regex must reliably match the metric **name** only; the first
alphabetically-stable match is chosen.

### Persistence format changes

If you change `config.json` schema, update **both** `Endpoint.to_dict` /
`Endpoint.from_dict` **and** `Registry.save` / `Registry.load` / `_apply_config`,
plus `Endpoint.to_snapshot` / `from_snapshot` and the management API payloads.
The daemon is the single writer; the TUI only sends commands. Bump version
handling for backward compatibility (there is currently no migration layer —
an unknown schema is silently ignored on load).

### Adding a management command

Add the operation to `control_service.py`, then expose it through
`management.py` and (if the browser should use it) `web.py` under `/ui/api`.
Add a method to `control.py` and `backend.py` (both `LocalBackend` and
`DaemonBackend`) for TUI use. The TUI must call the backend, never mutate
`Registry` directly. Add coverage in `tests/test_daemon.py`,
`tests/test_web.py` (and `tests/test_app.py` for embedded behaviour).

## Conventions

- Type hints are enforced by review convention (project uses full annotations
  with `from __future__ import annotations`).
- Thread safety: guard shared mutation behind the `Registry`/`Stats` `RLock`;
  never mutate an `Endpoint` from two coroutines simultaneously without care.
- Errors in background/streaming paths are logged, not raised to the caller.
- When adding a route, add a corresponding assertion to `test_proxy.py`.

## Health-checking your change

After modifying the checker/proxy/daemon, run the pytest suite
(`.venv/bin/python -m pytest tests/`) and confirm all pass. Then start
`llmodem` (daemon-backed) and smoke-test the proxy with:

```bash
curl http://127.0.0.1:8000/v1/models | jq '.data[].id'
curl http://127.0.0.1:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"deepseek-v4-flash-0731","messages":[{"role":"user","content":"hi"}]}'
```

An optional standalone smoke (`smoke.py`) spins up two mock upstreams sharing a
model to exercise `/v1/models` accumulation, load-aware pick, mid-flight
failover and the `+`/`-` reorder bindings headlessly.
