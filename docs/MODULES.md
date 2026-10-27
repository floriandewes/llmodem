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
| `APP_DIR` | `$LLMODEM_DIR` or the project root | base dir override via env var; default = the directory containing the `llmodem/` package (no fixed path) |
| `LLMODEM_PROXY_*` / `LLMODEM_MANAGEMENT_*` / `LLMODEM_WEB_*` | env | bind/port/token overrides applied after config load (Docker/deployments) |
| `CONFIG_PATH` | `APP_DIR/config.json` | |
| `DEFAULT_PROXY_HOST` | `"0.0.0.0"` | |
| `DEFAULT_PROXY_PORT` | `8000` | |
| `DEFAULT_CHECK_INTERVAL` | `30` | seconds |
| `DEFAULT_MANAGEMENT_HOST` / `DEFAULT_MANAGEMENT_PORT` | `127.0.0.1` / `8765` | local control-plane listener |
| `DEFAULT_WEB_HOST` / `DEFAULT_WEB_PORT` | `127.0.0.1` / `8080` | browser UI listener |
| `DEFAULT_MAX_BODY_MB` / `DEFAULT_BODY_CAP_ENABLED` | `512.0` / `True` | proxy request-body cap (Settings → Audio) |
| `DEFAULT_MAX_CONCURRENT_AUDIO` | `1` | serialize whisper audio jobs |
| `ENDPOINT_SERVICES` / `DEFAULT_ENDPOINT_SERVICE` | `auto/chat/audio/embedding/image` / `auto` | per-endpoint declared service |
| `SERVICE_CAPABILITIES` | dict | capabilities implied by a declared service |
| `_VISION_HINTS`, `_EMBEDDING_HINTS`, `_IMAGE_HINTS`, `_AUDIO_HINTS` | compiled regexes | heuristics for capability guessing (`_AUDIO_HINTS` also matches `large-v[0-9]`) |

### Functions

#### `suggest_name(raw: str) -> str`
Proposes an endpoint name from its **host and port**, e.g. `192.168.1.10:8000`
(just the host when no port is given). Used by the add form so two servers on
the same host but different ports get distinct names. Raises `ValueError` for
unparseable input (same as `normalize_url`).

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
heuristic. Audio also matches whisper-family names such as `large-v3-turbo`
(via `large-v[0-9]`). Per-endpoint service declarations (below) override the
heuristic.

### `class Endpoint`
Holds **persisted** config and **live runtime** state.

Persisted (via `to_dict`/`from_dict`): `id` (defaults to a 12-hex uuid),
`name`, `base_url` (normalised), `api_key`, `enabled`, `order`, `service`
(`auto` | `chat` | `audio` | `embedding` | `image`), plus `extra`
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
  order); `find_online_endpoints_with_model(model)`;
  `model_capabilities(model, online_only=True)` (union of guessed capabilities
  across endpoints — used by the proxy to keep service routing honest and by
  the TUI to label each model's service); `all_models()` →
  `{model: [endpoint_name,...]}`.
- `model_order` / `move_model(model, delta)` — the user's model ordering, which
  also drives the fallback chain (`model_fallback_chain()` /
  `fallback_model_order()`).
- `snapshot()` — serialisable full state (persisted config + endpoint runtime
  state) for the daemon control plane.
- `apply_snapshot(data)` — replace the in-memory view from a daemon snapshot
  without writing config (used by the TUI's remote backend).
- `from_snapshot(data, path=None)` — construct a read-only Registry view.
- `management_host` / `management_port` / `management_token` /
  `management_token_required` — local control-plane settings (persisted under
  `management`).
- `web_host` / `web_port` / `web_token` / `web_token_required` /
  `web_session_secret` / `web_secure_cookie` — browser UI listener and
  session/login settings (persisted under `web`).
- `_apply_env_overrides()` — applies `LLMODEM_PROXY_*`, `LLMODEM_MANAGEMENT_*`,
  and `LLMODEM_WEB_*` overrides after config load; environment wins over
  config. `load()` applies these even when no config file exists (fresh Docker
  volume).
- `ensure_web_session_secret()` — returns the persistent web session signing
  secret, generating and saving one when absent.
- `proxy_token` — optional access token for the local listener (persisted as
  `proxy.token`).
- `proxy_token_required` — on/off switch (persisted as `proxy.require_token`)
  deciding whether the token is enforced. When the key is absent in an old
  config, it defaults to `bool(proxy_token)` so previously-tokenised setups
  keep enforcing.
- `body_cap_enabled` / `max_body_mb` / `max_concurrent_audio` — the Settings →
  Audio controls (persisted as `proxy.body_cap_enabled`, `proxy.max_body_mb`,
  `proxy.max_concurrent_audio`). `max_body_bytes` is a computed property:
  `max_body_mb * 1024**2`, or `0` (no cap) when disabled.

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
- `start()` / `stop()` manage the aiohttp runner/site lifecycle. `start()`
  creates a **single** long-lived `aiohttp.ClientSession` (15-min total
  timeout, 10s connect, 120s socket-read); `stop()` closes it. The
  `web.Application` is built with `client_max_size=registry.max_body_bytes`
  (raising aiohttp's 1 MiB default), and `update_limits()` re-applies the
  Settings → Audio body cap / audio concurrency live (aiohttp reads
  `_client_max_size` per request). Audio requests acquire a lazily-created
  `asyncio.Semaphore(registry.max_concurrent_audio)` so whisper jobs do not run
  in parallel.

Service capability (`_SERVICE_CAPABILITY` in `proxy.py`): each proxied action
maps to the capability it needs — `embeddings`→embedding,
`images/generations`→image, `audio/transcriptions` & `audio/speech`→audio.
Actions not listed are text services that must not fall back onto an
audio/embedding/image model. This is what makes whisper speech-to-text route
to whisper endpoints instead of the default chat model.

- `_check_token(request)` / `_token_ok(request, token)` — enforce the token on
  `/v1` requests when `registry.proxy_token_required` is on: missing/invalid
  yields **401** `invalid_api_key`, and it fails closed if the switch is on but
  no token is set. Switch off (or blank) leaves the listener open. `/health` is
  not gated.

Handlers:
- `_health` — returns `{status: ok, uptime_s}` (never token-gated).
- `_models` — requires the token when one is set; aggregates discovered models
  across enabled endpoints; for a
  model id served by multiple hosts it **accumulates** every endpoint name
  into `endpoints: [...]` (and `owned_by` lists them). Injects `default_model`
  and the `"default"` alias when a default model is configured.
- `_route(action)` — little factory returning the per-action handler.
- `_load_key(ep)` / `_eligible_online(model)` — score online endpoints by
  `(queue, running, priority order)`; `_eligible_online` returns the
  load-sorted candidate list for a model.
- `_pick_fallback_target(requested_model, action, exclude)` — walks the fallback
  chain, skipping models already tried and models whose detected capabilities
  do not fit `action` (so audio never falls back to chat, chat never to audio).
- `_resolve(requested_model, action)` → `RouteDecision` — the routing logic
  described in ARCHITECTURE §5. On a direct model match it carries the
  load-sorted `candidates` for failover.
- `_handle(request, action)` — reads/parses the body, extracts `model` +
  `stream`. JSON bodies are read normally; form/multipart bodies (audio
  transcription) have their `model` field read via `form_field()`. Calls
  `_resolve`, rewrites the outgoing body's `model` (`replace_form_field()` for
  forms), then runs the decision.
- `_run(decision, ...)` — executes a decision: short-circuits error outcomes,
  otherwise forwards. For the direct-match path it iterates the load-sorted
  candidates (at most `_MAX_ATTEMPTS = 2`), failing over on `_UpstreamFailed`
  (5xx / timeout / transport), then applies `unavailable_model_policy` when
  all fail.
- `_forward(...)` — streams to one upstream via the shared session, handles
  non-200 (relays, except 5xx which raises `_UpstreamFailed`), streams SSE or
  returns the full body, records stats.
- `_record(...)` — writes an `AccessRecord` to `Stats`.

Helpers: `form_field(body, content_type, name)` / `replace_form_field(body,
content_type, name, value)` (urlencoded + multipart readers/rewriters that
leave uploaded binary untouched); `_upstream_target(action, request)` (maps
action → URL path suffix; `passthrough` → captured `{tail}`).

### Streaming behaviour
- If the request had `stream=true`, or the action is chat and the upstream
  replied `text/event-stream`, llmodem relays chunks with `StreamResponse`.
  A failure after the stream has started is committed (best effort) — it is
  **not** failed over, since the client already received bytes.
- Non-200 upstream responses are relayed verbatim (body + status) except
  5xx, which the proxy treats as a failover trigger.

### Limitations
- At most one failover attempt (two attempts total). If both fail, the
  `unavailable_model_policy` applies.
- TLS termination is not implemented; the listener is plain HTTP.
- Connectivity/misconfig errors that can't be failed over surface as
  `502 proxy_error`.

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
- `_loop(ep)` — per-endpoint loop: calls `_check`, fires `_emit`, sleeps
  `check_interval_s`.
- `_check(ep)` — performs one probe:
  - `GET {base}/models` with Bearer auth if an API key is set (30s timeout).
  - **On 200**: sets `online=True`, resets `_probe_fail_streak`, records model
    list + capability map. Capabilities come from the endpoint's declared
    `service` (`SERVICE_CAPABILITIES`) when it is not `auto`, else from
    `detect_capabilities()` per model. If `scrape_metrics`, calls
    `metrics.scrape_endpoint` (reusing the shared client) and derives a real
    `tokens_s` rate via `_derive_tokens_rate`.
  - **On failure**: calls `_probe_failed()`. A *soft* failure (timeout or 5xx)
    increments `_probe_fail_streak` and keeps a currently-online endpoint
    online until `_PROBE_FAILURES_BEFORE_DOWN = 2` in a row; a *hard* failure
    (connection/transport error) marks it down immediately. A single busy
    worker timeout therefore no longer flaps the endpoint out of routing.
- `_probe_failed(ep, msg, *, soft, latency=None)` — records the error and
  applies the soft/hard debounce described above.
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
Immutable-ish record of one proxied request: `ts` (epoch float), `endpoint_name`,
`requested_model`, `served_model`, `action`, `status`, `duration_ms`,
`tokens_in`/`tokens_out` (default 0), `note`, `source_ip` (client address),
`prompt`/`reply`, and a stable `id` (used by the control plane to fetch detail
on demand). `as_row()` renders the ACCESS display row; the inspect modal leads
with `source_ip`. `to_dict()`/`from_dict()` serialise summaries or full detail.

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
- `all_stats()`, `stats_for(ep_id)`, `recent(n=20)`, `get_record(id)`,
  `snapshot(n, include_detail=False)`, `from_records(records)`, `uptime`.

Internally a bounded deque (`maxlen=500`) keeps memory bounded. The daemon
serves summaries via the management API; full prompt/reply detail is fetched
by record id only when requested.

---

## `llmodem/metrics.py`

Lightweight Prometheus `/metrics` scraper.

- `_METRIC_LINE` — compiled regex matching a single Prometheus text line.
- `_parse_metrics_text(text) -> dict[str, float]` — returns `{name: value}` for
  the **last** occurrence of each metric name; ignores comments/`#` lines and
  unparseable lines; never raises.
- `_extract(parsed)` — selects the counters of interest (`tokens_total`,
  `queue`, `running`, `gpu_util`, `cache_util`, `swapped`) by regex over metric
  names; picks the first alphabetical match for stability. `tokens_total` is
  the raw cumulative token counter (a delta gives a rate);
  `vllm_num_preemptions_total` is **not** matched. Returns `{"metrics": ...,
  "raw_count": N}`.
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
roles; this is the largest file (~460 loc).

### Modal screens
All modals use the shared `.modal` size (80% of the screen) and are centred.

- `AddEditModal(registry, mode, endpoint=None)` → `Optional[dict] | None`.
  Add/edit form: URL input with **live normalisation preview** (auto-fills the
  name field from host for `add` mode), name, API key (masked), Prometheus
  scrape toggle, and a **Service** selector (`auto`/`chat`/`audio`/
  `embedding`/`image`) that overrides the name heuristic for that endpoint.
  Enter submits, Esc cancels.
- `ConfirmModal(message)` → `bool`. **Keyboard-only — no buttons**: `y` = yes,
  `n` / `enter` / `esc` = no. Enter is deliberately routed to *no* so a stray
  Enter never triggers the destructive/quit action.
- `SettingsModal(registry)` → `Optional[dict] | None`. Tabs: **General**
  (unavailable-model policy), **Security** (proxy token + enforcement switch),
  and **Audio** (request-body cap on/off + max MB, and max concurrent audio
  jobs). Saving applies `registry.body_cap_enabled` / `max_body_mb` /
  `max_concurrent_audio` and calls `Proxy.update_limits()` so the running
  listener picks them up.
- `ModelSelectModal(registry)` → `Optional[str]`. Pick/set the default model
  from the union of discovered models (or type a custom id). The option list is
  focused on open so ↑/↓ arrow keys drive selection by default; the text field
  is an optional override/filter.
- `ChatModal(registry)` → no result. A small chat window for quick chit-chat:
  an `Input` + a read-only `Log` history plus a **model picker** (`Select`,
  `#chat-model`). Submitting a message POSTs the whole conversation to the local
  proxy's `/v1/chat/completions` with the model **selected in this window** —
  it starts at the configured default but is never silently forced to it; see
  `_model_options()`/`on_select_changed()`. Traffic flows through real
  routing/fallback and shows up in the access table. `Esc` closes. Uses an
  `httpx.AsyncClient` worker (120s timeout). The request targets `_chat_bind(
  proxy_host)`: the configured `proxy_host` when it is a real bind address,
  loopback (`127.0.0.1`) for the `0.0.0.0` catch-all.
- `HelpModal` → no result. **Keyboard reference** reached via `h`: lists every
  function key (`_HELP_ROWS`) with a one-line description, including the
  `Ctrl+P` command palette. Keyboard-only; closes with `h`, `Esc`, or `Enter`.
  No buttons and no mouse requirement.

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
- Three tables: endpoints (name/address/status/lat/models/load — `address`
  shows `host:port`), models (model/**service**/endpoints/sel — `service` is
  the detected capability label from `_service_label()`, e.g. `audio` for
  whisper, `embedding`, `image`, `chat`, `chat (vision)`), access
  (source/requested/served). Refreshed every 2s via `set_interval(2.0, ...)`.
- On startup the ENDPOINTS window is explicitly focused so the initial
  selection is deterministic.
- All modal screens share one size — **80% of the screen, centred
  horizontally and vertically** — so pop-ups do not jump around; the shared
  size lives on the `.modal` CSS class (`ModalScreen { align: center middle; }`).
- A collapsible **debug log** panel pinned to the bottom of the screen. It is a
  `Log` widget fed from a bounded in-memory buffer that a
  `TuiLogHandler` (a `logging.Handler`) writes captured application log records
  into. `_refresh_logs()` drains new records on each refresh tick; `l` toggles
  the panel between expanded and collapsed. Collapsed state uses
  `display: none` — the panel is **fully removed** from the layout, not shrunk
  to a thin handle. History is retained while collapsed and re-shown on
  re-open.
- Lifecycle: `on_mount` starts the configured backend. In daemon mode
  (`LlmodemApp(client=...)`) this only attaches/refreshes; quitting the TUI
  does **not** stop the daemon. In embedded mode (`LlmodemApp(registry)`) it
  starts/stops the in-process proxy + checker for tests/`--embedded`.
- All endpoint/settings/probe mutations go through `LocalBackend` or
  `DaemonBackend`; the TUI no longer writes the Registry directly.
- `_refresh_all` pulls a snapshot from the daemon in remote mode, updates the
  read-only Registry/Stats views, and also appends daemon log records to the
  debug panel.
- Status rendering: disabled / checking… / UP (with metrics) / online / DOWN.
- Load column renders tokens/s, queue, running, GPU util from scraped metrics.
- Models table is capped at 300 rows for display.

### `main()`
Installs a `TuiLogHandler` on the root logger (capturing application log output
into the in-TUI debug panel instead of stderr, so the terminal top stays clean),
builds a `Registry` (from default `CONFIG_PATH`), and runs `LlmodemApp(reg).run()`.
This is the embedded entrypoint; the CLI/daemon-backed path is `cli.py`.

---

## `llmodem/cli.py`

Primary console entrypoint (`llmodem = "llmodem.cli:main"`). Subcommands:

- `tui` (default, `--no-start`, `--embedded`) — ensure a daemon is healthy,
  then attach `LlmodemApp(client=...)`; `--embedded` uses the historical
  single-process `LlmodemApp(registry)` mode.
- `daemon` — run `daemon.main()` in the foreground.
- `start` — spawn a detached daemon with `LLMODEM_DIR`/`PYTHONPATH` set, wait
  for `/api/v1/health`, print URLs.
- `stop` — request `/api/v1/shutdown`, fall back to SIGTERM via the PID file.
- `status` — print daemon health.

---

## `llmodem/daemon.py`

Headless daemon lifecycle: validates that proxy/management/web ports all differ,
starts `Proxy` + `Checker` + `ControlService` + `ManagementServer` +
`WebServer`, writes/removes `llmodem-daemon.json`, installs SIGTERM/SIGINT
handlers, and stops all components cleanly. `setup_logging()` installs stdout +
`LogBufferHandler` so logs are both visible and available to the control plane.

---

## `llmodem/control_service.py`

Shared control-plane operations used by both `management.py` and `web.py`.
Validates and applies endpoint CRUD/reorder, model/default ordering, settings,
probes, access/log retrieval, health/state snapshots, and shutdown. Raises
`ControlError` with HTTP status/code so each frontend can map errors.

---

## `llmodem/management.py`

Local control-plane aiohttp API under `/api/v1` (see `docs/DAEMON.md` for the
route table). Includes optional bearer-token auth (`/health` ungated), state
snapshots, endpoint CRUD/reorder, settings (applied live), immediate probes,
access summaries/detail, log polling, and graceful shutdown. It delegates to
`ControlService`. The management runner disables per-request access logs so the
TUI debug panel is not flooded by its own 2 s polling.

---

## `llmodem/web.py` / `llmodem/web_auth.py` / `llmodem/webui/`

Browser UI served by the daemon on a separate listener:

- `web.py` — aiohttp BFF under `/ui/api`, static asset serving, session auth,
  CSRF enforcement, security headers, and SSE chat relay to the local proxy.
- `web_auth.py` — HMAC-signed session cookies, token fingerprinting, CSRF
  helpers, and a per-client login rate limiter.
- `webui/` — `index.html`, `app.js` (vanilla ES modules), `styles.css`, and
  vendored Pico CSS (MIT). No build step or CDN.
- The browser never receives the management token; the BFF calls
  `ControlService` directly. See `docs/WEBUI.md`.

---

## `llmodem/control.py`

`ControlClient` — synchronous httpx client for the management API, used by the
TUI. `connect_host()` maps `0.0.0.0`/empty binds to loopback for local clients.
`ControlError` carries HTTP status/code and is also used by `ControlService`.

---

## `llmodem/backend.py`

- `LocalBackend` — historical in-process TUI+proxy/checker mode (tests,
  `--embedded`).
- `DaemonBackend` — remote mode: refreshes read-only Registry/Stats snapshots,
  sends mutations through `ControlClient`, fetches access detail/logs, and
  deliberately does not stop the daemon on TUI unmount.

---

## `llmodem/logbuf.py`

Bounded sequence-numbered log buffer + logging handler used by the daemon; the
management API and web BFF expose entries via `/logs` for the TUI/web log
panel.

---

## `seed_config.py`

One-shot helper that generates an initial `config.json` from a hardcoded
`SEED` list of known endpoints, written to the same location the app uses
(`CONFIG_PATH` — the project root by default, `$LLMODEM_DIR` if set). Exits 0
without overwriting if the config already exists. Not part of the package; run
directly: `.venv/bin/python seed_config.py`.

---

## `run.sh`

`exec .venv/bin/python -m llmodem` from the project directory. Convenience
launcher only; this now auto-starts the daemon and opens the TUI.

---

## Docker assets

- `Dockerfile` — multi-stage build; runtime image has no build tooling, runs
  as UID/GID 10001, uses `/data`, exposes 8000/8080/8765, and runs
  `llmodem daemon` under a healthcheck/SIGTERM.
- `docker-compose.yml` — local example with a named `/data` volume and env
  overrides for proxy, management, and web listeners.
- `.dockerignore` — keeps tests/docs/runtime files out of the build context.
- `scripts/docker-smoke.sh` — build + run + proxy/management/web health checks
  for CI.
- `.github/workflows/ci.yml` — pytest + Docker smoke job.
- Textual is an optional extra (`llmodem[tui]`); the daemon image installs only
  the base `aiohttp`/`httpx` dependencies.
