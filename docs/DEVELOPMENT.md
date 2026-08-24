# llmodem — Development

Setup, testing, and extension notes for contributors.

---

## Prerequisites

- Python >= 3.11 (project targets 3.14 locally via `uv`).
- `uv` for environment management (or your preferred venv tool).
- Network reachability to your backend endpoints.

## Setup

```bash
cd ~/quantenland.ai/llmodem
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python textual aiohttp httpx
.venv/bin/python seed_config.py   # optional, only first time
.venv/bin/python -m llmodem       # start TUI + proxy
```

or just `./run.sh`.

## Running the tests

The tests are standalone asyncio scripts (they are **not** a `pytest` suite —
no fixtures or discovery), each starting mock aiohttp upstreams on fixed local
ports:

```bash
.venv/bin/python test_proxy.py     # routing / rewriting / fallback
.venv/bin/python test_checker.py   # probing / capabilities / metrics
.venv/bin/python test_app.py       # Textual Pilot TUI smoke test (headless)
```

Note: the test files write a temporary `.test-config.json` in the project root
and clean up after themselves. Don't run two tests concurrently (fixed ports,
shared temp file).

If `.venv` tooling changes, reinstall deps with the `uv pip install` line above.

## Extending

### Add a new OpenAI endpoint route

In `proxy.py` `_setup_routes()`:
```python
app.router.add_post("/v1/your/new/path", self._route("your/action"))
```
The `_CONTENT_TYPES` map in `proxy.py` is documentation only — update it for
consistency. Routing, rewriting and stats handling are generic; most new routes
need nothing else.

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
- Thread safety: guard shared mutation behind the `Registry`/`Stats` `RLock`;
  never mutate an `Endpoint` from two coroutines simultaneously without care.
- Errors in background/streaming paths are logged, not raised to the caller.
- When adding a route, add a corresponding assertion to `test_proxy.py`.

## Health-checking your change

After modifying the checker or proxy, run the three test scripts and confirm
"all ... tests passed". Then start `llmodem` and smoke-test the proxy with:

```bash
curl http://127.0.0.1:8000/v1/models | jq '.data[].id'
curl http://127.0.0.1:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"deepseek-v4-flash-0731","messages":[{"role":"user","content":"hi"}]}'
```
