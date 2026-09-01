"""Background health-check & model-discovery engine.

Runs one asyncio task per enabled endpoint. Each task periodically:
  - GETs {base}/models to learn availability (latency, reachability)
  - refreshes the model list & capability guesses
  - opportunistically scrapes prometheus /metrics
Writes results back onto the Endpoint objects and notifies the UI via a
callable callback (set by the TUI at startup).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional

import httpx

from .endpoints import Endpoint, Registry, DEFAULT_CHECK_INTERVAL, detect_capabilities
from . import metrics as metrics_mod

log = logging.getLogger("llmodem.checker")

# How long to wait before retrying an endpoint whose last probe did not report
# it healthy (unreachable, HTTP error, or never resolved). A healthy endpoint
# waits the full `check_interval_s`; a degraded one retries after this short
# backoff so it comes back as soon as the host is reachable again, instead of
# hanging in DOWN/"checking" for the whole check interval (which forced a
# manual `r`). Per-endpoint override via `ep.extra["down_retry_s"]`.
DEFAULT_DOWN_RETRY_S = 5.0


class Checker:
    def __init__(self, registry: Registry, on_update: Optional[Callable[[], None]] = None) -> None:
        self.registry = registry
        self.on_update = on_update
        self._tasks: dict[str, asyncio.Task] = {}
        self._stop = False
        # One httpx.AsyncClient for the process lifetime (reused for every
        # probe and /metrics scrape), closed on shutdown.
        self._client: Optional[httpx.AsyncClient] = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(10.0))
        return self._client

    async def start(self) -> None:
        self._stop = False
        for ep in self.registry.ordered():
            if ep.enabled:
                self._spawn(ep)

    def _spawn(self, ep: Endpoint) -> None:
        if ep.id in self._tasks:
            return
        self._tasks[ep.id] = asyncio.create_task(self._loop(ep), name=f"check-{ep.id}")

    def _drop(self, ep_id: str) -> None:
        t = self._tasks.pop(ep_id, None)
        if t:
            t.cancel()

    def on_endpoints_changed(self) -> None:
        """Reconcile running tasks with the registry (after add/remove)."""
        ids = {e.id for e in self.registry.ordered() if e.enabled}
        for ep_id in list(self._tasks):
            if ep_id not in ids:
                self._drop(ep_id)
        for ep in self.registry.ordered():
            if ep.enabled and ep.id not in self._tasks:
                self._spawn(ep)

    async def stop(self) -> None:
        self._stop = True
        for t in self._tasks.values():
            t.cancel()
        self._tasks.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _loop(self, ep: Endpoint) -> None:
        interval = float(ep.extra.get("check_interval_s", DEFAULT_CHECK_INTERVAL))
        down_retry = float(ep.extra.get("down_retry_s", DEFAULT_DOWN_RETRY_S))
        # Degraded endpoints retry on a short backoff instead of the full
        # check interval, so a host that momentarily fails recovers on its own
        # (no manual `r`) as soon as it is reachable again.
        degraded_backoff = max(0.5, min(down_retry, interval))
        # check immediately on start
        while not self._stop:
            try:
                await self._check(ep)
                self._emit()
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                log.exception("checker loop error for %s", ep.name)
            healthy = ep.online is True
            await asyncio.sleep(interval if healthy else degraded_backoff)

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
                models = [m.get("id") for m in data.get("data", []) if isinstance(m, dict)]
                models = [m for m in models if m]
                ep.online = True
                ep.latency_ms = duration
                ep.last_error = None
                ep.last_checked = time.time()
                ep.models = models
                caps: dict[str, list[str]] = {}
                for m in models:
                    for c in detect_capabilities(m):
                        caps.setdefault(c, []).append(m)
                ep.capabilities = caps
                if ep.extra.get("scrape_metrics", True):
                    try:
                        ep.metrics = await metrics_mod.scrape_endpoint(
                            ep.base_url, ep.api_key, client=self._http())
                        ep.metrics_error = None
                        self._derive_tokens_rate(ep)
                    except Exception as e:  # noqa: BLE001
                        ep.metrics_error = str(e)
                        ep.metrics = {}
                return
            # non-200
            ep.online = False
            ep.latency_ms = duration
            ep.last_error = f"HTTP {r.status_code}"
            ep.last_checked = time.time()
        except httpx.RequestError as e:
            ep.online = False
            ep.latency_ms = None
            ep.last_error = f"unreachable ({type(e).__name__})"
            ep.last_checked = time.time()
        except Exception as e:  # noqa: BLE001
            ep.online = False
            ep.latency_ms = None
            ep.last_error = f"error: {e}"
            ep.last_checked = time.time()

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
