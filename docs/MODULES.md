# llmodem — Module Reference

Detailed technical reference for each source module. API-level detail, not
usage instructions (see `README.md` for usage).

---

## `llmodem/endpoints.py`

Config handling, the `Endpoint` record, the `Registry` store, URL
normalisation, and capability-name heuristics.

### Module state / constants

| symbol | value | note |
|---|---|---|
| `APP_DIR` | `$LLMODEM_DIR` or `~/quantenland.ai/llmodem` | base dir override via env var |
| `CONFIG_PATH` | `APP_DIR/config.json` | |
| `LOG_PATH` | `APP_DIR/llmodem.log` | **defined but unused** — no module writes it |
| `DEFAULT_PROXY_HOST` | `"127.0.0.1"` | |
| `DEFAULT_PROXY_PORT` | `8000` | |
| `DEFAULT_CHECK_INTERVAL` | `30` | seconds |
| `_VISION_HINTS`, `_EMBEDDING_HINTS`, `_IMAGE_HINTS`, `_AUDIO_HINTS` | compiled regexes | heuristics for capability guessing |

### Functions

#### `normalize_url(raw: str) -> str`
Normalises user-entered text into `scheme://host[:port]/v1` form:
- strips whitespace and trailing `/`
- prepends `http://` if no scheme
- validates scheme/host/port with regexes
- if a non-root path is present it is trusted as-is; otherwise `/v1` is
  appended.
Raises `ValueError` on empty or malformed input.
> Note: a numeric-looking ccTLD-less host like `10.10.1.11:8000` normalises as
> shown; explicit paths are trusted and do **not** get `/v1` forced.

#### `detect_capabilities(model_id: str) -> set[str]`
Regex-sniffs a model id and returns a subset of
`{"vision","embedding","image","audio"}`. Conservative by design but purely
heuristic.

### `class Endpoint`
Holds **persisted** config and **live runtime** state.

Persisted (via `to_dict`/`from_dict`): `id` (defaults to a 12-hex uuid),
`name`, `base_url` (normalised), `api_key`, `enabled`, `order`, plus `extra`
dict (carries `check_interval_s`, `scrape_metrics`).

Runtime-only (never persisted): `online`, `latency_ms`, `last_error`,
`last_checked`, `models` (list), `capabilities` (dict: capability → model ids),
`metrics` (dict), `metrics_error`.

Properties: `client_base` (returns `base_url`). `to_dict()`/`from_dict()`
handle serialisation/deserialisation.

### `class Registry`
Owning, thread-safe-ish store for endpoints + global settings. Guards state
with `threading.RLock` (callers are expected to hold it for compound ops).

Constructor auto-loads from `path` (`CONFIG_PATH` default).

Persistence:
- `load()` — reads JSON, builds `Endpoint`s, sorts by order; resets defaults on
  parse error (prints, keeps previous in-memory state).
- `save()` — serialises config, writes atomically-ish (plain `write_text`),
  then re-normalises orders.
- `_reindex_orders()` — rewrites `order` to contiguous `0..n-1`.

CRUD / queries:
- `add(name, base_url, api_key="")` → `Endpoint` (auto-sets default endpoint if
  none).
- `remove(ep_id)` → `bool`; repoints default if it was removed.
- `rename(ep_id, new_name)`; `set_enabled(ep_id, enabled)`; `move(ep_id, delta)`
  (reorder ±1).
- `get(ep_id)`; `ordered()`; `enabled_ordered()`; `default_endpoint()` (uses
  `default_endpoint_id`, else first enabled).
- `has_model(ep, model)`; `find_endpoints_with_model(model)` (respects enabled
  order); `all_models()` → `{model: [endpoint_name,...]}`.

Each mutating method calls `save()`, so config is persisted on every change.

---

## `llmodem/proxy.py`

Implements the OpenAI-compatible proxy over aiohttp.

### Constants
`_CONTENT_TYPES` — a static map of action names (not actually consulted by the
routing logic beyond documentation).

### `class Proxy(registry, stats, host, port)`
- `_setup_routes()` registers:
  - `GET /health`
  - `GET /v1/models`
  - `POST /v1/chat/completions`, `/v1/completions`, `/v1/embeddings`,
    `/v1/moderations`, `/v1/images/generations`, `/v1/audio/transcriptions`,
    `/v1/audio/speech`
  - `* /v1/{tail:.*}` → passthrough (generic).
- `start()` / `stop()` manage the aiohttp runner/site lifecycle.

Handlers:
- `_health` — returns `{status: ok, uptime_s}`.
- `_models` — aggregates discovered models across enabled endpoints, tagging
  `owned_by` with the owning endpoint name; injects `default_model` if absent.
- `_route(action)` — little factory returning the per-action handler.
- `_resolve(requested_model)` → `(Endpoint|None, serve_model, note)` — the
  routing/fallback logic described in ARCHITECTURE §5.
- `_handle(request, action)` — reads/parses the body (JSON vs form/multipart),
  extracts `model` + `stream`, calls `_resolve`, rewrites the outgoing body's
  `model`, then delegates to `_forward`.
- `_forward(...)` — streams to the upstream, handles non-200, streams SSE back
  or returns full body, records stats.
- `_record(...)` — writes an `AccessRecord` to `Stats`.

Helpers: `_map_action(action)` (maps action name to URL path suffix;
`passthrough` → `""`), `_json_dumps(obj)`.

### Streaming behaviour
- If the request had `stream=true`, or the action is chat and the upstream
  replied `text/event-stream`, llmodem relays chunks with `StreamResponse` and
  increments a heuristic token counter per chunk that looks like a
  `"delta"/"text"/"data:"` chunk.
- Non-200 upstream responses are relayed verbatim (body + status) as JSON or
  text.
- Upstream `ClientTimeout(total=900)` (15 min).
- On any exception → `502` with the error message.

### Limitations
- No cross-endpoint retry on upstream failure.
- TLS termination is not implemented; the listener is plain HTTP.
- Connectivity/misconfig errors surface as `502 proxy_error`.

---

## `llmodem/checker.py`

Background health-check & model-discovery engine.

### `class Checker(registry, on_update=None)`
Maintains one asyncio task per **enabled** endpoint, reconciled against the
registry:
- `start()` — spawns tasks for all enabled endpoints.
- `_spawn(ep)` / `_drop(ep_id)` — create/cancel tasks.
- `on_endpoints_changed()` — reconciles running tasks with the current registry
  (call after add/remove/toggle).
- `stop()` — cancels all tasks.
- `_loop(ep)` — per-endpoint loop: calls `_check`, fires `_emit`, sleeps
  `check_interval_s`.
- `_check(ep)` — performs one probe:
  - `GET {base}/models` with Bearer auth if an API key is set (10s timeout).
  - **On 200**: sets `online=True`, latency, clears `last_error`, records model
    list + capability map; if `scrape_metrics`, calls
    `metrics.scrape_endpoint` (on failure records `metrics_error`).
  - **On non-200**: marks offline with `HTTP <status>`.
  - **On transport error**: marks offline with `unreachable (<type>)`.
  - **On other exception**: offline with `error: <e>`.
- `_emit()` — calls the `on_update` callback defensively; any exception logged
  and swallowed.

All results are written directly onto the `Endpoint` objects; the TUI reads them
on its 2s refresh tick.

---

## `llmodem/stats.py`

Thread-safe request statistics.

### `@dataclass AccessRecord`
Immutable-ish record of one proxied request: `ts` (epoch float), `endpoint_name`,
`requested_model`, `served_model`, `action`, `status`, `duration_ms`,
`tokens_in`/`tokens_out` (default 0), `note`. `as_row()` renders a display row.

### `@dataclass EndpointStats`
Per-endpoint aggregates: `requests`, `errors`, `total_duration_ms`,
`tokens_in/out`, plus Prometheus-derived fields (`metric_up`,
`vllm_tokens_s`, `vllm_queue`, `vllm_running`, `gpu_util`, `metric_raw`).
`avg_latency_ms` property computes mean latency.

### `class Stats(max_log=500)`
- `upsert_endpoint(ep_id, name)` — get-or-create an `EndpointStats` (updates
  name on rename).
- `record(rec)` — matches the `EndpointStats` by endpoint *name* (with a
  fallback that keys by the raw name if unknown), increments counters, treats
  `status >= 400` or `0` as an error, appends to the bounded deque log.
- `all_stats()`, `stats_for(ep_id)`, `recent(n=20)`, `uptime`.

Internally a bounded deque (`maxlen=500`) keeps memory bounded.

---

## `llmodem/metrics.py`

Lightweight Prometheus `/metrics` scraper.

- `_METRIC_LINE` — compiled regex matching a single Prometheus text line.
- `_parse_metrics_text(text) -> dict[str, float]` — returns `{name: value}` for
  the **last** occurrence of each metric name; ignores comments/`#` lines and
  unparseable lines; never raises.
- `_extract(parsed)` — selects the counters of interest (`tokens_s`, `queue`,
  `running`, `gpu_util`, `cache_util`, `swapped`) by regex over metric names;
  picks the first alphabetical match for stability. Returns `{"metrics": ...,
  "raw_count": N}`.
- `scrape_endpoint(base_url, api_key="", timeout=8.0)` — tries
  `{base}/metrics` and `{base_minus_/v1}/metrics`; returns the extracted info on
  the first 200 or raises `RuntimeError("no /metrics at ...")`. Never crashes on
  malformed bodies.

---

## `llmodem/stats.py` / `llmodem/__init__.py` / `__main__.py`

- `__init__.py` — package metadata (`__version__`, `APP_NAME`).
- `__main__.py` — `from .app import main; main()`.

---

## `llmodem/app.py`

Textual TUI — the foreground control surface. See ARCHITECTURE for component
roles; this is the largest file (~460 loc).

### Modal screens
- `AddEditModal(registry, mode, endpoint=None)` → `Optional[dict] | None`.
  Add/edit form: URL input with **live normalisation preview** (auto-fills the
  name field from host for `add` mode), name, API key (masked), Prometheus
  scrape toggle. Enter submits, Esc cancels.
- `ConfirmModal(message)` → `bool`. **Keyboard-only — no buttons**: `y` = yes,
  `n` / `enter` / `esc` = no. Enter is deliberately routed to *no* so a stray
  Enter never triggers the destructive/quit action.
- `ModelSelectModal(registry)` → `Optional[str]`. Pick/set the default model
  from the union of discovered models (or type a custom id). The option list is
  focused on open so ↑/↓ arrow keys drive selection by default; the text field
  is an optional override/filter.
- `ChatModal(registry)` → no result. A small chat window for quick chit-chat:
  an `Input` + a read-only `Log` history. Submitting a message POSTs the whole
  conversation to the local proxy's `/v1/chat/completions` (default model) so
  traffic flows through real routing/fallback and shows up in the access table.
  Replies are streamed back into the log; `Esc` closes. Uses an
  `httpx.AsyncClient` worker (120s timeout).

### `class LlmodemApp(App)`
- Binds a **uniform, cursor-only** keymap shared by every window: `←`/`→`
  switch window (intentionally `priority`, so DataTable's own horizontal
  scrolling is preempted — consistency across windows wins), `↑`/`↓` move the
  selection (native), `n` add, `e` edit, `space` toggle enable/disable, `x`
  delete, `m` default model, `c` chat window, `r` check-now, `l`
  collapse/expand the debug log, `q` quit. The game-style `a`/`d`/`w`/`s` and
  `⇧D` delete alias were removed; the WASD-style reorder keys are gone, so
  reordering is only available via `Registry.move()` (kept as a no-key API).
- The ENDPOINTS table is an `EndpointTable` (a `DataTable` subclass) whose
  priority `enter` binding opens the edit popup for the selected row, because a
  plain `DataTable` consumes Enter for cursor selection and never bubbles it.
- Three tables: endpoints (name/status/lat/models/caps/load),
  models (model/endpoints/caps/sel), access (time/ep/requested/served/action/
  st/dur/note). Refreshed every 2s via `set_interval(2.0, ...)`.
- A collapsible **debug log** panel pinned to the bottom of the screen. It is a
  `Log` widget fed from a bounded in-memory buffer that a
  `TuiLogHandler` (a `logging.Handler`) writes captured application log records
  into. `_refresh_logs()` drains new records on each refresh tick; `l` toggles
  the panel between expanded and collapsed. Collapsed state uses
  `display: none` — the panel is **fully removed** from the layout, not shrunk
  to a thin handle. History is retained while collapsed and re-shown on
  re-open.
- Lifecycle: `on_mount` starts proxy + checker and sets the subtitle to the
  proxy URL; `on_unmount` stops refresh, checker, proxy.
- Status rendering: disabled / checking… / UP (with metrics) / online / DOWN.
- Load column renders tokens/s, queue, running, GPU util from scraped metrics.
- Models table is capped at 300 rows for display.

### `main()`
Installs a `TuiLogHandler` on the root logger (capturing application log output
into the in-TUI debug panel instead of stderr, so the terminal top stays clean),
builds a `Registry` (from default `CONFIG_PATH`), and runs `LlmodemApp(reg).run()`.

---

## `seed_config.py`

One-shot helper that generates an initial `config.json` from a hardcoded
`SEED` list of known endpoints. Exits 0 without overwriting if the config
already exists. Not part of the package; run directly:
`.venv/bin/python seed_config.py`.

---

## `run.sh`

`exec .venv/bin/python -m llmodem` from the project directory. Convenience
launcher only.
