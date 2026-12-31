"""Background health-check & model-discovery engine.

Runs one asyncio task per enabled endpoint. Each task periodically:
  - GETs {base}/models to learn availability (latency, reachability)
  - refreshes the model list & capability guesses
  - opportunistically scrapes prometheus /metrics
A second task, for each park endpoint, polls GET /admin/resident on the
same interval. That is how parked models show up. There is no GET /admin/park.
Writes results back onto the Endpoint objects and notifies the UI via a
callable callback (set by the TUI at startup).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Callable, Optional

import httpx

from .endpoints import (Endpoint, Registry, DEFAULT_CHECK_INTERVAL,
                        DEFAULT_PARK_CHECK_INTERVAL,
                        MODEL_META_RESERVED_KEYS, extract_context_length,
                        detect_capabilities, SERVICE_CAPABILITIES)
from . import metrics as metrics_mod
from .park import (RESIDENT_TIMEOUT_S, admin_resident_url, is_park_endpoint,
                   parse_park_status, request_headers as park_request_headers)

log = logging.getLogger("llmodem.checker")

# One slow/failed probe must not take a healthy endpoint out of service: a busy
# whisper job can make /v1/models time out while the endpoint is still serving.
# A *soft* failure (timeout, 5xx) keeps the endpoint online until this many
# happen in a row; a *hard* failure (connection refused / transport error)
# marks it down immediately.
_PROBE_FAILURES_BEFORE_DOWN = 2

# `/v1/models` can itself queue behind a long cold prefill on a local backend
# (hundreds of thousands of prompt tokens). A 30 s probe timeout marked such a
# healthy-but-busy endpoint offline after two checks, after which routing
# skipped it entirely. Keep the probe timeout in the same order as realistic
# prefills; hard connection failures still mark the host down immediately.
_PROBE_TIMEOUT_S = 300.0


class Checker:
    def __init__(self, registry: Registry, on_update: Optional[Callable[[], None]] = None) -> None:
        self.registry = registry
        self.on_update = on_update
        self._tasks: dict[str, asyncio.Task] = {}
        self._park_tasks: dict[str, asyncio.Task] = {}
        self._resident_unauth_until: dict[str, float] = {}
        self._park_refresh_task: Optional[asyncio.Task] = None
        self._loop_ref: Optional[asyncio.AbstractEventLoop] = None
        self._stop = False
        # One httpx.AsyncClient for the process lifetime (reused for every
        # probe and /metrics scrape), closed on shutdown.
        self._client: Optional[httpx.AsyncClient] = None

    def _http(self) -> httpx.AsyncClient:
        # A generous read timeout: a busy audio worker or a host in a long
        # prompt pass can be slow to answer even /v1/models (see
        # _PROBE_FAILURES_BEFORE_DOWN for the debounce).
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(_PROBE_TIMEOUT_S))
        return self._client

    async def start(self) -> None:
        self._stop = False
        self._loop_ref = asyncio.get_running_loop()
        for ep in self.registry.ordered():
            if ep.enabled:
                self._spawn(ep)

    def _spawn(self, ep: Endpoint) -> None:
        if ep.id not in self._tasks:
            self._tasks[ep.id] = asyncio.create_task(
                self._loop(ep), name=f"check-{ep.id}")
        self._spawn_park(ep)

    def _spawn_park(self, ep: Endpoint) -> None:
        if not is_park_endpoint(ep) or ep.id in self._park_tasks:
            return
        self._park_tasks[ep.id] = asyncio.create_task(
            self._park_loop(ep), name=f"park-{ep.id}")

    def _drop(self, ep_id: str) -> None:
        t = self._tasks.pop(ep_id, None)
        if t:
            t.cancel()
        p = self._park_tasks.pop(ep_id, None)
        if p:
            p.cancel()

    def on_endpoints_changed(self) -> None:
        """Reconcile running tasks with the registry (after add/remove)."""
        live = {e.id: e for e in self.registry.ordered() if e.enabled}
        for ep_id in list(self._tasks):
            if ep_id not in live:
                self._drop(ep_id)
        for ep_id in list(self._park_tasks):
            ep = live.get(ep_id)
            if ep is None or not is_park_endpoint(ep):
                p = self._park_tasks.pop(ep_id, None)
                if p:
                    p.cancel()
        for ep in live.values():
            self._resident_unauth_until.pop(ep.id, None)
            if ep.id not in self._tasks:
                self._spawn(ep)
            else:
                self._spawn_park(ep)

    def trigger_park_refresh(self) -> None:
        """Thread-safely schedule an immediate re-poll of all park endpoints."""
        loop = self._loop_ref
        if self._stop or loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._schedule_park_refresh)
        except RuntimeError:
            pass

    def _schedule_park_refresh(self) -> None:
        if self._stop:
            return
        if self._park_refresh_task is not None and not self._park_refresh_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._park_refresh_task = loop.create_task(
            self._refresh_all_park_states(), name="park-refresh-now")

    async def _refresh_all_park_states(self) -> None:
        changed = False
        for ep in self.registry.ordered():
            if not ep.enabled or not is_park_endpoint(ep):
                continue
            try:
                if await self._poll_resident(ep):
                    changed = True
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.debug("immediate resident refresh failed for %s",
                          ep.name, exc_info=True)
        if changed:
            self._emit()

    async def stop(self) -> None:
        self._stop = True
        if self._park_refresh_task is not None:
            self._park_refresh_task.cancel()
            self._park_refresh_task = None
        for t in list(self._tasks.values()) + list(self._park_tasks.values()):
            t.cancel()
        self._tasks.clear()
        self._park_tasks.clear()
        self._resident_unauth_until.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _loop(self, ep: Endpoint) -> None:
        interval = float(ep.extra.get("check_interval_s", DEFAULT_CHECK_INTERVAL))
        # check immediately on start
        while not self._stop:
            try:
                await self._check(ep)
                self._emit()
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                log.exception("checker loop error for %s", ep.name)
            await asyncio.sleep(interval)

    def _emit(self) -> None:
        cb = self.on_update
        if cb:
            try:
                cb()
            except Exception:  # noqa: BLE001
                log.exception("on_update callback failed")

    async def _check(self, ep: Endpoint) -> None:
        headers = {"Authorization": f"Bearer {ep.api_key}"} if ep.api_key else {}
        url = ep.base_url.rstrip("/") + "/models"
        start = time.time()
        try:
            r = await self._http().get(url, headers=headers)
            duration = (time.time() - start) * 1000.0
            if r.status_code == 200:
                try:
                    data = r.json()
                except Exception:
                    data = {}
                models: list[str] = []
                model_meta: dict[str, dict] = {}
                wants_llamacpp_props = False
                for item in data.get("data", []):
                    if not isinstance(item, dict):
                        continue
                    mid = item.get("id")
                    if not mid or not isinstance(mid, str):
                        continue
                    models.append(mid)
                    extra = {
                        k: v for k, v in item.items()
                        if k not in MODEL_META_RESERVED_KEYS
                    }
                    nested = extra.get("meta")
                    if (
                        (item.get("owned_by") == "llamacpp"
                         or (isinstance(nested, dict) and "n_ctx_train" in nested))
                        and "max_model_len" not in extra
                        and "context_length" not in extra
                    ):
                        wants_llamacpp_props = True
                    model_meta[mid] = extra

                if wants_llamacpp_props:
                    props_ctx = await self._fetch_llamacpp_n_ctx(ep, headers)
                    if props_ctx is not None:
                        for extra in model_meta.values():
                            extra.setdefault("context_length", props_ctx)
                            nested = extra.get("meta")
                            if isinstance(nested, dict):
                                extra["meta"] = {**nested, "n_ctx": props_ctx}

                for extra in model_meta.values():
                    if "max_model_len" not in extra and "context_length" not in extra:
                        ctx = extract_context_length(extra)
                        if ctx is not None:
                            extra["context_length"] = ctx

                ep.online = True
                ep._probe_fail_streak = 0
                ep.latency_ms = duration
                ep.last_error = None
                ep.last_checked = time.time()
                ep.models = models
                ep.model_meta = model_meta
                if ep.sync_auto_name():
                    self.registry.save()
                caps: dict[str, list[str]] = {}
                declared = ep.service if ep.service != "auto" else None
                for m in models:
                    if declared is not None:
                        # Explicit service declaration pins every model on this
                        # endpoint to that service's capability (e.g. a whisper
                        # host whose checkpoints are named "large-v3-turbo").
                        for c in SERVICE_CAPABILITIES.get(declared, set()):
                            caps.setdefault(c, []).append(m)
                    else:
                        for c in detect_capabilities(m):
                            caps.setdefault(c, []).append(m)
                ep.capabilities = caps
                if ep.extra.get("scrape_metrics", True):
                    try:
                        ep.metrics = await metrics_mod.scrape_endpoint(
                            ep.base_url, ep.api_key, client=self._http())
                        ep.metrics_error = None
                        self._derive_tokens_rate(ep)
                        self._account_metrics_tokens(ep)
                        m_state = parse_park_status(
                            (ep.metrics.get("metrics") or {}))
                        if m_state is not None:
                            self._apply_park_state(ep, m_state)
                    except Exception as e:  # noqa: BLE001
                        ep.metrics_error = str(e)
                        ep.metrics = {}
                return
            # non-200: reachable but not serving /models. A 5xx may just be a
            # busy worker, so treat it as soft; a 4xx is a hard misconfig.
            self._probe_failed(ep, f"HTTP {r.status_code}",
                               soft=r.status_code >= 500, latency=duration)
        except httpx.TimeoutException as e:
            # Endpoint answered too slowly (e.g. busy transcribing) -> soft.
            self._probe_failed(ep, f"probe timeout ({type(e).__name__})",
                               soft=True)
        except httpx.RequestError as e:
            self._probe_failed(ep, f"unreachable ({type(e).__name__})",
                               soft=False)
        except Exception as e:  # noqa: BLE001
            self._probe_failed(ep, f"error: {e}", soft=False)

    async def _fetch_llamacpp_n_ctx(self, ep: Endpoint, headers: dict[str, str]) -> Optional[int]:
        """Best-effort read of active runtime ``n_ctx`` from llama-server ``/props``."""
        base = ep.base_url.rstrip("/")
        root = base[:-3] if base.endswith("/v1") else base
        try:
            r = await self._http().get(root + "/props", headers=headers, timeout=2.0)
            if r.status_code != 200:
                return None
            payload = r.json()
            if not isinstance(payload, dict):
                return None
            dgs = payload.get("default_generation_settings")
            if isinstance(dgs, dict):
                n_ctx = dgs.get("n_ctx")
                if not isinstance(n_ctx, bool) and isinstance(n_ctx, (int, float)) and int(n_ctx) > 0:
                    return int(n_ctx)
        except Exception:  # noqa: BLE001
            return None
        return None

    def _probe_failed(self, ep: Endpoint, msg: str, *, soft: bool,
                      latency: Optional[float] = None) -> None:
        """Record a failed probe, debouncing soft failures.

        A soft failure while the endpoint is currently online is ignored until
        `_PROBE_FAILURES_BEFORE_DOWN` consecutive ones; this keeps a busy but
        healthy endpoint routable. Hard failures always mark it down.
        """
        ep.latency_ms = latency
        ep.last_error = msg
        ep.last_checked = time.time()
        ep._probe_fail_streak += 1
        if (soft and ep.online is True
                and ep._probe_fail_streak < _PROBE_FAILURES_BEFORE_DOWN):
            return
        ep.online = False
        ep.park_state = None

    def _park_interval(self, ep: Endpoint) -> float:
        check_interval = float(ep.extra.get("check_interval_s", DEFAULT_CHECK_INTERVAL))
        env_raw = os.environ.get("LLMODEM_PARK_CHECK_INTERVAL", "").strip()
        default_park = DEFAULT_PARK_CHECK_INTERVAL
        if env_raw:
            try:
                v = float(env_raw)
                if v > 0:
                    default_park = v
            except ValueError:
                pass
        park_interval = float(ep.extra.get("park_check_interval_s", default_park))
        return max(0.01, min(park_interval, check_interval))

    async def _park_loop(self, ep: Endpoint) -> None:
        """Poll resident/parked status frequently for park-capable endpoints.

        The first poll runs immediately, then again on the fast park interval
        (default 3 s, or ``check_interval_s`` when smaller). A slow
        ``/v1/models`` probe does not delay this. A 404 is not cached:
        ``/admin/resident`` is retried on the next interval. ``GET /admin/park``
        is not called.
        """
        while not self._stop:
            try:
                if await self._poll_resident(ep):
                    self._emit()
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                log.exception("resident poll error for %s", ep.name)
            await asyncio.sleep(self._park_interval(ep))

    async def _poll_resident(self, ep: Endpoint) -> bool:
        """Refresh ``ep.park_state`` from ``GET /admin/resident`` or ``/metrics``.

        Returns true when the displayed state changes. When ``/admin/resident``
        returns 401/404 or is unavailable, falls back to ``tensorfold:parked`` /
        ``tensorfold:resident_mask`` from ``/v1/metrics`` (scraping fresh
        metrics on the fast park cadence when needed). The park action itself
        stays ``POST /admin/park``.
        """
        if not is_park_endpoint(ep):
            return False
        now = time.monotonic()
        token = (getattr(ep, "park_token", "") or "").strip() or os.environ.get(
            "TF_PARK_TOKEN", "")
        skip_resident = (not token and now < self._resident_unauth_until.get(ep.id, 0.0))
        state: Optional[str] = None
        status_code: Optional[int] = None
        if not skip_resident:
            state, status_code = await self._fetch_resident(ep, token)
            if status_code == 401 and not token:
                # Back off unauthenticated 401s for 30s while scraping /metrics
                # on the fast park interval instead of spamming 401 in the log.
                self._resident_unauth_until[ep.id] = now + float(DEFAULT_CHECK_INTERVAL)
            elif status_code == 200:
                self._resident_unauth_until.pop(ep.id, None)
        if state is None:
            cached = parse_park_status((ep.metrics.get("metrics") or {}))
            if (status_code == 401 or skip_resident) and ep.extra.get("scrape_metrics", True):
                try:
                    scraped = await metrics_mod.scrape_endpoint(
                        ep.base_url, ep.api_key, client=self._http())
                    ep.metrics = scraped
                    ep.metrics_error = None
                    self._account_metrics_tokens(ep)
                    state = parse_park_status((scraped.get("metrics") or {}))
                except Exception:  # noqa: BLE001
                    state = cached
            else:
                state = cached
        return self._apply_park_state(ep, state)

    async def _fetch_resident(
        self, ep: Endpoint, token: str
    ) -> tuple[Optional[str], Optional[int]]:
        try:
            response = await self._http().get(
                admin_resident_url(ep.base_url),
                headers=park_request_headers(token),
                timeout=RESIDENT_TIMEOUT_S,
            )
        except Exception:  # noqa: BLE001 - status poll must not take the host down
            log.debug("resident poll failed for %s", ep.name, exc_info=True)
            return None, None
        if response.status_code != 200:
            return None, response.status_code
        try:
            return parse_park_status(response.json()), 200
        except Exception:  # noqa: BLE001
            return None, 200

    def _apply_park_state(self, ep: Endpoint, state: Optional[str]) -> bool:
        previous = ep.park_state
        if state == "active":
            if ep.park_state != "parking":
                ep.park_state = "active"
        elif state == "parked":
            if ep.park_state not in ("parking", "loading"):
                ep.park_state = "parked"
        return ep.park_state != previous

    def _derive_tokens_rate(self, ep: Endpoint) -> None:
        """Convert a cumulative token counter into a tokens/s rate.

        The scraper hands us a cumulative `tokens_total` counter (it is not a
        rate, and `vllm_num_preemptions_total` is not matched). We compute a
        real rate as the delta of that counter over the elapsed time between
        this and the previous probe. With only one sample there is no rate, so
        `tokens_s` is left absent (the TUI hides it rather than mis-label it).
        """
        m = (ep.metrics.get("metrics") or {})
        total = m.get("tokens_total")
        if total is None:
            m.pop("tokens_s", None)
            ep._tokens_prev_total = None
            ep._tokens_prev_ts = None
            return
        now = time.time()
        prev_total = ep._tokens_prev_total
        prev_ts = ep._tokens_prev_ts
        if (prev_total is not None and prev_ts is not None and now > prev_ts
                and total >= prev_total):
            dt = now - prev_ts
            if dt > 0:
                m["tokens_s"] = (total - prev_total) / dt
            else:
                m.pop("tokens_s", None)
        else:
            # first sample (or counter reset) — no rate yet
            m.pop("tokens_s", None)
        ep._tokens_prev_total = total
        ep._tokens_prev_ts = now

    def _account_metrics_tokens(self, ep: Endpoint) -> None:
        """Persist generated-token deltas from scraped Prometheus counters."""
        m = (ep.metrics.get("metrics") or {})
        total = m.get("tokens_total")
        if total is None:
            return
        self.registry.record_metrics_tokens(ep.id, total)
