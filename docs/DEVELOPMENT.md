# llmodem — Development

Setup, testing, and extension notes for contributors.

---

## Prerequisites

- Python >= 3.11 (`requires-python` in `pyproject.toml`). Any 3.11+ that
  runs Textual / aiohttp is fine; the README example uses 3.12.
- `uv` for environment management (or your preferred venv tool).
- Network reachability to your backend endpoints.

## Setup

```bash
cd ~/quantenland.ai/llmodem-dev
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python textual aiohttp httpx pytest
.venv/bin/python seed_config.py   # optional, only first time
.venv/bin/python -m llmodem       # start TUI + proxy
```

Config is written to `~/quantenland.ai/llmodem/config.json` (override with
`LLMODEM_DIR`), not into this repo.

Or just `./run.sh` once the venv exists.

## Running the tests

The tests are a **pytest** suite in `tests/`, each spinning up mock aiohttp
upstreams on **ephemeral ports** with an isolated temp config, so they can run
in parallel:

```bash
.venv/bin/python -m pytest tests/                    # full suite
.venv/bin/python -m pytest tests/test_proxy.py       # routing / failover / load
.venv/bin/python -m pytest tests/test_checker.py     # probing / metrics / rate
.venv/bin/python -m pytest tests/test_app.py         # Textual Pilot TUI smoke
.venv/bin/python -m pytest tests/ -n 3               # parallel (pytest-xdist)
```

The `test_app.py` suite asserts the add path **probes a runtime-added endpoint
immediately** (it must leave "checking…" without pressing `r`) and that an
endpoint added through the modal **persists across a simulated restart** (a
fresh `Registry` at the same config path still contains it). Keep these green
when touching the add/edit or config-save flows. `test_checker.py` also asserts
a **degraded endpoint is re-probed on the short backoff** (`down_retry_s`),
not the full check interval, so it self-recovers without a manual `r`.

Tests use Random-allocated ports and per-test temp configs, so they do not
clash and need no shared scratch files.

`pytest` is not a runtime dependency in `pyproject.toml`; install it into
the venv as above. For parallel runs also install `pytest-xdist`.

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
`Endpoint.from_dict` **and** `Registry.save` / `Registry.load`, and bump version
handling for backward compatibility (there is currently no migration layer —
an unknown schema is silently ignored on load).

## Conventions

- Type hints are enforced by review convention (project uses full annotations
  with `from __future__ import annotations`).
- Thread safety: the proxy runs on its own thread/loop; guard shared
  mutation behind the `Registry`/`Stats` `RLock`. Endpoint field writes from
  the checker vs reads from the proxy thread rely on that plus CPython
  atomic assignment of new lists.
- Errors on the forwarding path that can still fail over are raised as
  `_UpstreamFailed`; after the client has bytes, stream errors are logged
  and the stream is terminated cleanly.
- When adding a route, add a corresponding test in `tests/test_proxy.py`.

## Health-checking your change

After modifying the checker or proxy, run the pytest suite
(`.venv/bin/python -m pytest tests/`) and confirm all pass. Then start
`llmodem` and smoke-test the proxy with:

```bash
curl http://127.0.0.1:8000/v1/models | jq '.data[].id'
curl http://127.0.0.1:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"deepseek-v4-flash-0731","messages":[{"role":"user","content":"hi"}]}'
```

An optional standalone smoke (`smoke.py`) spins up two mock upstreams sharing a
model to exercise `/v1/models` accumulation, load-aware pick, mid-flight
failover and the `+`/`-` reorder bindings headlessly.
