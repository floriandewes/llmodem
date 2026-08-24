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

NGINX_DEFAULT = {"error": "nginx closed connection", "latency_ms": None, "online": False}


class Checker:
    def __init__(self, registry: Registry, on_update: Optional[Callable[[], None]] = None) -> None:
        self.registry = registry
        self.on_update = on_update
        self._tasks: dict[str, asyncio.Task] = {}
        self._stop = False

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
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(url, headers=headers)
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
                        ep.metrics = await metrics_mod.scrape_endpoint(ep.base_url, ep.api_key)
                        ep.metrics_error = None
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
