"""Backends for the TUI.

``LocalBackend`` keeps the historical in-process TUI+proxy mode (used by the
existing test suite and ``--embedded``). ``DaemonBackend`` is the production
path: it talks to a separate llmodem daemon over the management API and never
owns the proxy/checker lifecycle.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from .checker import Checker
from .control import ControlClient
from .endpoints import (MIN_PROXY_SOCK_READ_S, MIN_PROXY_TOTAL_S, Registry)
from .park import park_model as run_park
from .proxy import Proxy
from .stats import AccessRecord, Stats

log = logging.getLogger("llmodem.backend")


class _ProxyStub:
    """No-op proxy handle for remote mode; the daemon owns the listener."""

    def update_limits(self) -> None:
        return None


class _CheckerStub:
    """No-op checker handle for remote mode; the daemon owns probing."""

    def on_endpoints_changed(self) -> None:
        return None


class LocalBackend:
    is_remote = False

    def __init__(self, registry: Registry) -> None:
        self.reg = registry
        self.stats = Stats()
        self.proxy = Proxy(registry, self.stats, registry.proxy_host,
                           registry.proxy_port)
        self.checker = Checker(registry)

    async def start(self) -> None:
        await self.proxy.start()
        await self.checker.start()

    async def stop(self) -> None:
        await self.checker.stop()
        await self.proxy.stop()

    async def shutdown(self) -> None:
        # No separate daemon in embedded mode. The TUI's unmount always
        # calls stop(), which ends the in-process proxy and checker.
        return None

    def refresh(self) -> None:
        # State is already live in this process.
        return None

    async def check_now(self) -> None:
        self.checker.on_endpoints_changed()
        for ep in [e for e in self.reg.ordered() if e.enabled]:
            try:
                await self.checker._check(ep)
            except Exception:  # noqa: BLE001
                log.exception("manual check failed for %s", ep.name)

    # ---- mutations (same behaviour the TUI used to perform directly) ----
    def add_endpoint(self, *, name: str, url: str, api_key: str = "",
                     scrape_metrics: bool = True,
                     service: str = "auto") -> Any:
        ep = self.reg.add(name, url, api_key)
        ep.extra["scrape_metrics"] = bool(scrape_metrics)
        ep.service = service
        self.reg.save()
        self.checker.on_endpoints_changed()
        return ep

    def update_endpoint(self, ep_id: str, **fields: Any) -> None:
        ep = self.reg.get(ep_id)
        if ep is None:
            return
        if "name" in fields and fields["name"]:
            ep.name = str(fields["name"]).strip() or ep.name
        if "url" in fields:
            ep.base_url = str(fields["url"])
        if "base_url" in fields:
            ep.base_url = str(fields["base_url"])
        if "api_key" in fields:
            ep.api_key = str(fields["api_key"] or "")
        if "enabled" in fields:
            ep.enabled = bool(fields["enabled"])
        if "service" in fields:
            ep.service = str(fields["service"] or ep.service)
        if "scrape_metrics" in fields:
            ep.extra["scrape_metrics"] = bool(fields["scrape_metrics"])
        self.reg.save()
        self.checker.on_endpoints_changed()

    def delete_endpoint(self, ep_id: str) -> None:
        self.reg.remove(ep_id)
        self.checker.on_endpoints_changed()

    def set_endpoint_enabled(self, ep_id: str, enabled: bool) -> None:
        self.reg.set_enabled(ep_id, enabled)
        self.checker.on_endpoints_changed()

    def move_endpoint(self, ep_id: str, delta: int) -> None:
        self.reg.move(ep_id, delta)

    def move_model(self, model: str, delta: int) -> None:
        self.reg.move_model(model, delta)

    def set_default_model(self, model: Optional[str]) -> None:
        # Blank clears the default: no model is substituted for another.
        self.reg.default_model = (model or "").strip() or None
        self.reg.save()

    def park_model(self, model: str) -> dict:
        # Sheds ranks on the endpoints that serve this model. Does not
        # remove the model or the endpoint.
        return run_park(self.reg, model)

    def set_model_enabled(self, model: str, enabled: bool) -> None:
        self.reg.set_model_enabled(model, enabled)

    def update_settings(self, values: dict) -> None:
        reg = self.reg
        if "unavailable_model_policy" in values:
            reg.unavailable_model_policy = values["unavailable_model_policy"]
        if "proxy_token" in values:
            reg.proxy_token = values["proxy_token"]
        if "proxy_token_required" in values:
            reg.proxy_token_required = bool(values["proxy_token_required"])
        if "body_cap_enabled" in values:
            reg.body_cap_enabled = bool(values["body_cap_enabled"])
        if "max_body_mb" in values:
            reg.max_body_mb = values["max_body_mb"]
        if "max_concurrent_audio" in values:
            reg.max_concurrent_audio = values["max_concurrent_audio"]
        if "proxy_sock_read_s" in values:
            reg.proxy_sock_read_s = max(
                float(values["proxy_sock_read_s"]), MIN_PROXY_SOCK_READ_S)
        if "proxy_total_s" in values:
            reg.proxy_total_s = max(
                float(values["proxy_total_s"]), MIN_PROXY_TOTAL_S)
        if "management_token" in values:
            reg.management_token = values["management_token"]
        if "management_token_required" in values:
            reg.management_token_required = bool(
                values["management_token_required"])
        reg.save()
        self.proxy.update_limits()

    def access_detail(self, record_id: str) -> Optional[AccessRecord]:
        return self.stats.get_record(record_id)

    def daemon_logs_since(self, after: int) -> tuple[list[dict], int]:
        # Local mode already displays its own captured log buffer.
        return [], after


class DaemonBackend:
    is_remote = True

    def __init__(self, client: ControlClient) -> None:
        self.client = client
        self.reg = Registry.from_snapshot({})
        self.stats = Stats()
        self.proxy = _ProxyStub()
        self.checker = _CheckerStub()
        self._last_daemon_seq = 0

    async def start(self) -> None:
        self.refresh()

    async def stop(self) -> None:
        # The daemon keeps running; quitting the TUI must not stop it.
        self.client.close()

    async def shutdown(self) -> None:
        """Ask the daemon to exit.

        Only the obscure comma quit uses this. The normal TUI quit calls
        stop(), which closes the client and leaves the daemon running.
        This is the same management endpoint ``llmodem stop`` posts to.
        """
        try:
            await asyncio.to_thread(self.client.shutdown)
        except Exception as e:  # noqa: BLE001 - the TUI still closes
            log.warning("daemon shutdown failed: %s", e)

    def refresh(self) -> None:
        try:
            state = self.client.state(access_limit=200, include_detail=False)
        except Exception as e:  # noqa: BLE001 - keep the last good snapshot
            log.warning("daemon state refresh failed: %s", e)
            return
        self.reg = Registry.from_snapshot(state.get("registry", {}))
        self.stats = Stats.from_records(
            (state.get("stats") or {}).get("access", []))

    async def check_now(self) -> None:
        await asyncio.to_thread(self.client.check_now)
        self.refresh()

    def add_endpoint(self, *, name: str, url: str, api_key: str = "",
                     scrape_metrics: bool = True,
                     service: str = "auto") -> Any:
        self.client.add_endpoint(name=name, url=url, api_key=api_key,
                                 scrape_metrics=scrape_metrics,
                                 service=service)
        self.refresh()
        return self.reg.get_by_name(name)

    def update_endpoint(self, ep_id: str, **fields: Any) -> None:
        self.client.update_endpoint(ep_id, **fields)
        self.refresh()

    def delete_endpoint(self, ep_id: str) -> None:
        self.client.delete_endpoint(ep_id)
        self.refresh()

    def set_endpoint_enabled(self, ep_id: str, enabled: bool) -> None:
        self.client.update_endpoint(ep_id, enabled=enabled)
        self.refresh()

    def move_endpoint(self, ep_id: str, delta: int) -> None:
        self.client.move_endpoint(ep_id, delta)
        self.refresh()

    def move_model(self, model: str, delta: int) -> None:
        self.client.move_model(model, delta)
        self.refresh()

    def set_default_model(self, model: Optional[str]) -> None:
        self.client.set_default_model(model)
        self.refresh()

    def park_model(self, model: str) -> dict:
        result = self.client.park_model(model)
        self.refresh()
        return result

    def set_model_enabled(self, model: str, enabled: bool) -> None:
        self.client.set_model_enabled(model, enabled)
        self.refresh()

    def update_settings(self, values: dict) -> None:
        self.client.update_settings(values)
        self.refresh()

    def access_detail(self, record_id: str) -> Optional[AccessRecord]:
        try:
            data = self.client.access_detail(record_id)
        except Exception as e:  # noqa: BLE001 - record may have aged out
            log.warning("access detail fetch failed: %s", e)
            return None
        return AccessRecord.from_dict(data)

    def daemon_logs_since(self, after: int) -> tuple[list[dict], int]:
        try:
            data = self.client.logs_since(after, limit=500)
        except Exception as e:  # noqa: BLE001 - logs are best-effort
            log.warning("daemon log fetch failed: %s", e)
            return [], after
        entries = data.get("entries", [])
        return entries, int(data.get("last_seq", after))
