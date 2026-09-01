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
| `DEFAULT_PROXY_HOST` | `"127.0.0.1"` | |
| `DEFAULT_PROXY_PORT` | `8000` | |
| `DEFAULT_CHECK_INTERVAL` | `30` | seconds |
| `UNAVAILABLE_MODEL_POLICIES` | `("error", "fallback")` | |
| `DEFAULT_UNAVAILABLE_MODEL_POLICY` | `"fallback"` | intentional for experimental fleets |
| `DEFAULT_MODEL_ALIAS` | `"default"` | literal id clients may send |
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
`metrics` (dict), `metrics_error`, plus `_tokens_prev_total` /
`_tokens_prev_ts` for the tokens/s delta.

Properties: `client_base` (returns `base_url`). `to_dict()`/`from_dict()`
handle serialisation/deserialisation.

### `class Registry`
Owning, thread-safe-ish store for endpoints + global settings. Guards state
with `threading.RLock` (callers are expected to hold it for compound ops).

Constructor auto-loads from `path` (`CONFIG_PATH` default).

Persistence:
- `load()` — reads JSON, builds `Endpoint`s, sorts by order; resets defaults on
  parse error (prints, keeps previous in-memory state).
- `save()` — serialises config, writes atomically (`.tmp` + `os.replace`), then
  `chmod 600`s the file (plaintext API keys), then re-normalises orders.
- `_reindex_orders()` — rewrites `order` to contiguous `0..n-1`.

CRUD / queries:
- `add(name, base_url, api_key="")` → `Endpoint`.
- `remove(ep_id)` → `bool`.
- `rename(ep_id, new_name)`; `set_enabled(ep_id, enabled)`; `move(ep_id, delta)`
  (reorder ±1).
- `get(ep_id)`; `ordered()`; `enabled_ordered()`; `online_enabled_ordered()`.
- `has_model(ep, model)`; `find_endpoints_with_model(model)` (respects enabled
  order); `find_online_endpoints_with_model(model)`; `all_models()` →
  `{model: [endpoint_name,...]}`.
- `model_order` / `move_model(model, delta)` — the user's model ordering, which
  also drives the fallback chain (`model_fallback_chain()` /
  `fallback_model_order()`).

Each mutating method calls `save()`, so config is persisted on every change.

---

## `llmodem/proxy.py`

Implements the OpenAI-compatible proxy over aiohttp.

### `class Proxy(registry, stats, host, port)`
- `_setup_routes()` registers:
  - `GET /health`
  - `GET /v1/models`
  - `POST /v1/chat/completions`, `/v1/completions`, `/v1/embeddings`,
    `/v1/moderations`, `/v1/images/generations`, `/v1/audio/transcriptions`,
    `/v1/audio/speech`
  - `* /v1/{tail:.*}` → passthrough (generic).
- `start()` / `stop()` — **dedicated daemon thread + event loop**
  (`llmodem-proxy`). `start()` creates a long-lived `aiohttp.ClientSession`
  on that loop (`total=900s`, `connect=10s`, `sock_read=120s`); `stop()`
  stops the loop, joins the thread, and the thread closes runner + session.
  This isolates SSE relay from the Textual/checker loop.

Handlers:
- `_health` — returns `{status: ok, uptime_s}`.
- `_models` — aggregates discovered models across enabled endpoints; for a
  model id served by multiple hosts it **accumulates** every endpoint name
  into `endpoints: [...]` (and `owned_by` lists them). Injects `default_model`
  and the `"default"` alias when a default model is configured.
- `_route(action)` — little factory returning the per-action handler.
- `_load_key(ep)` / `_eligible_online(model)` — score online endpoints by
  `(queue, running, priority order)` for the **direct-match** path.
- `_pick_fallback_target(...)` — walks `fallback_model_order()` (default
  model, then `model_order`). Currently takes `find_online_endpoints_with_model(...)[0]`
  (endpoint priority), **not** `_eligible_online`.
- `_resolve(requested_model)` → `RouteDecision` — ARCHITECTURE §5. Direct
  match carries load-sorted `candidates` for failover.
- `_handle` / `_run` — rewrite outgoing `model`, forward. Up to
  `_MAX_ATTEMPTS = 2` hosts per model; on `_UpstreamFailed` continue. When
  a model's hosts are exhausted, walk the fallback chain (`_exclude` skips
  already-failed models) rather than returning 502 while another model is
  reachable. Response body is **not** rewritten.
- `_forward` — one upstream via the shared session. 5xx / timeout /
  transport / empty SSE before first byte → `_UpstreamFailed`. 4xx is
  relayed. After the first SSE byte, the stream is committed.
- `_finish_stream` — if the upstream never sent `[DONE]` / `finish_reason`,
  append a synthetic `finish_reason: length` chunk + `[DONE]`.
- `_record` — `AccessRecord` including full `prompt` / `reply` / usage.

Helpers: `_upstream_target(action, request)` (maps action → URL path suffix;
`passthrough` → captured `{tail}`).

### Streaming behaviour
- Relays with `StreamResponse` only when upstream `Content-Type` is
  `text/event-stream` (not merely because the client set `stream: true`).
- `prepare()` is deferred until the first upstream chunk. If the upstream
  dies or sends nothing before then, nothing has been committed and the
  caller can fail over.
- After bytes have been sent, a cut stream is terminated with a synthetic
  terminal chunk + `[DONE]` (`TRUNCATED` in the access note) instead of a
  dangling chunked body.
- Non-5xx non-200 responses are relayed verbatim. 5xx raises
  `_UpstreamFailed`.

### Limitations
- At most two host attempts per model, then the fallback chain (or 404).
- Fallback host pick is not load-aware (see ARCHITECTURE §8).
- `sock_read=120` can abort slow generations.
- TLS termination is not implemented; the listener is plain HTTP.

---

## `llmodem/checker.py`

Background health-check & model-discovery engine.

### `class Checker(registry, on_update=None)`
Maintains one asyncio task per **enabled** endpoint, reconciled against the
registry. Reuses a **single** `httpx.AsyncClient` for the process lifetime
(lazily created, closed by `stop()`):
- `start()` — spawns tasks for all enabled endpoints.
- `_spawn(ep)` / `_drop(ep_id)` — create/cancel tasks.
- `on_endpoints_changed()` — reconciles running tasks with the current registry
  (call after add/remove/toggle).
- `stop()` — cancels all tasks and closes the shared client.
- `_loop(ep)` — per-endpoint loop: calls `_check`, fires `_emit`. After a
  **healthy** probe it sleeps `check_interval_s`; after a **degraded** probe
  (down / unresolved) it sleeps `down_retry_s` (`DEFAULT_DOWN_RETRY_S` = 5s,
  configurable per endpoint via `ep.extra["down_retry_s"]`) instead, so the
  endpoint re-probes promptly and self-recovers to UP without a manual `r`.
- `_check(ep)` — performs one probe:
  - `GET {base}/models` with Bearer auth if an API key is set (10s timeout).
  - **On 200**: sets `online=True`, latency, clears `last_error`, records model
    list + capability map; if `scrape_metrics`, calls
    `metrics.scrape_endpoint` (reusing the shared client) and derives a real
    `tokens_s` rate via `_derive_tokens_rate`.
  - **On non-200**: marks offline with `HTTP <status>`.
  - **On transport error**: marks offline with `unreachable (<type>)`.
  - **On other exception**: offline with `error: <e>`.
- `_derive_tokens_rate(ep)` — converts the cumulative `tokens_total` counter
  into a tokens/s rate as its delta over the elapsed time since the previous
  probe. With only one sample there is no rate, so `tokens_s` is left absent.
- `_emit()` — calls the `on_update` callback defensively; any exception logged
  and swallowed.

All results are written directly onto the `Endpoint` objects; the TUI reads them
on its 2s refresh tick.

---

## `llmodem/stats.py`

Thread-safe request statistics.

### `@dataclass AccessRecord`
Immutable-ish record of one proxied request: `ts`, `endpoint_name`,
`requested_model`, `served_model`, `action`, `status`, `duration_ms`,
`tokens_in`/`tokens_out`, `note`, plus inspect fields `prompt`, `reply`,
`usage_raw`. `as_row()` is the eight-column ACCESS table
(time, ep, requested, served, action, st, dur, note).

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
- `_extract(parsed)` — selects `tokens_total`, `queue`, `running`,
  `gpu_util`, `cache_util`, `swapped` by regex over metric names; first
  alphabetical match for stability. `tokens_total` is the cumulative
  counter (the checker turns a delta into `tokens_s`).
  `vllm_num_preemptions_total` is not matched. The `running` pattern still
  includes `vllm:num_requests_swapped` (can distort load pick). Returns
  `{"metrics": ..., "raw_count": N}`.
- `scrape_endpoint(base_url, api_key="", timeout=8.0, client=None)` — tries
  `{base}/metrics` and `{base_minus_/v1}/metrics`; returns the extracted info on
  the first 200 or raises `RuntimeError("no /metrics at ...")`. `client` may be
  a long-lived `httpx.AsyncClient` to reuse (the checker's shared client); when
  omitted a short-lived client is created. Never crashes on malformed bodies.

---

## `llmodem/stats.py` / `llmodem/__init__.py` / `__main__.py`

- `__init__.py` — package metadata (`__version__`, `APP_NAME`).
- `__main__.py` — `from .app import main; main()`.

---

## `llmodem/app.py`

Textual TUI — the foreground control surface. See ARCHITECTURE for component
roles; this is the largest file (~1200 loc).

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
- `ChatModal(registry, model=None)` → no result. Chat through the local
  proxy. Opens with the MODELS-window selection when `c` is pressed, else
  the default model; the in-window picker is never silently forced back to
  default. POSTs to `_chat_bind(proxy_host)` (`127.0.0.1` when the listener
  is `0.0.0.0`). `Esc` closes. `httpx` timeout 120s.
- `SettingsModal(registry)` → `Optional[dict]`. Tabbed; only **General** is
  populated. One radio set: `unavailable_model_policy` `error` | `fallback`.
  Enter saves, Esc cancels.
- `HelpModal` → no result. Keyboard reference via `h`.
- Inspect modal via `i` on an ACCESS row (full prompt/answer/latency/tokens).

### `class LlmodemApp(App)`
- **Window switching is Tab-only**: the screen's native `Tab` / `Shift+Tab`
  bindings (`app.focus_next` / `app.focus_previous`) move focus between the
  real windows — one press, straight to the next window. The three
  `ScrollableContainer` wrappers (`#endpoints`, `#models`, `#access`) are set
  `can_focus = False` in `on_mount` so Tab never stalls on a layout box. The
  arrow keys are deliberately **not** bound at app level, so they fall through
  to the focused window and perform in-window navigation only: `↑`/`↓` move the
  selection, `←`/`→` move horizontally. (There is no app-level
  `focus_window_*` arrow handling — window focus helpers were removed.)
- **The general legend is `GeneralFooter`** (a `Footer` subclass). Textual's
  stock Footer only shows a binding if it wins its key in the keyed
  `active_bindings` map, so already-claimed keys (`Tab`, the cursor arrows)
  never render on their own. `GeneralFooter.compose` therefore prepends them
  as the first items (bare key, most concise) and then emits the normal
  `show=True` bindings plus the command palette. Purely presentational — the
  nav entries map to the `noop` action and never intercept real keys.
- Other keys are uniform across windows: `+`/`-` move the selected
  row up/down (the selected endpoint in the ENDPOINTS window, or the selected
  model in the MODELS window), `n` add, `e` edit, `space` toggle
  enable/disable, `x` delete,
  `m` default model, `s` settings, `c` chat window, `h` show the keyboard
  reference (`HelpModal`), `i` opens the inspect modal for the selected
  ACCESS-window record (prompt/answer/latency/tokens), `r` check-now (runs an
  immediate probe of every
  enabled endpoint via the checker's shared client), `l` collapse/expand the
  debug log, `q` quit. `Ctrl+P` is bound to the Textual **command palette**
  (`command_palette`, auto-added since no conflicting binding exists).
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
- Add/edit probing: `action_add` and `action_edit` call
  `_probe_endpoints([ep.id])` after registering/saving the change, which runs
  `checker._check` on that endpoint immediately (the same probe the `r` key
  uses, in a "refresh"-group worker so it never blocks the render loop). A new
  or re-pointed endpoint is therefore never left in "checking…" waiting for its
  background task to be scheduled.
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
