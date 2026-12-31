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
from .endpoints import (MIN_PROXY_SOCK_READ_S, MIN_PROXY_TOTAL_S, Registry,
                        apply_endpoint_update, prepare_endpoint_specs)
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
        self.proxy.on_park_activity = self.checker.trigger_park_refresh

    async def start(self) -> None:
        await self.proxy.start()
        await self.checker.start()

    async def stop(self) -> None:
        await self.checker.stop()
        await self.proxy.stop()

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
                     park_token: str = "", scrape_metrics: bool = True,
                     service: str = "auto",
                     auto_name: Optional[bool] = None) -> Any:
        specs, effective_auto = prepare_endpoint_specs(
            url, name, auto_name=auto_name)
        eps = self.reg.add_many(
            specs, api_key=api_key,
            park_token=(park_token or "").strip(),
            scrape_metrics=bool(scrape_metrics),
            service=service, auto_name=effective_auto,
        )
        self.checker.on_endpoints_changed()
        return eps[0] if len(eps) == 1 else eps

    def update_endpoint(self, ep_id: str, **fields: Any) -> None:
        ep = self.reg.get(ep_id)
        if ep is None:
            return
        apply_endpoint_update(ep, fields)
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

    def reset_endpoint_tokens(self, ep_id: str) -> None:
        self.reg.reset_endpoint_tokens(ep_id)

    def reset_model_tokens(self, model: str) -> None:
        self.reg.reset_model_tokens(model)

    def reset_all_tokens(self) -> None:
        self.reg.reset_all_tokens()

    def token_stats(self, model: Optional[str] = None) -> dict:
        return self.reg.token_stats_snapshot(model=model)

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

    def shutdown_daemon(self) -> None:
        return None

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
                     park_token: str = "", scrape_metrics: bool = True,
                     service: str = "auto",
                     auto_name: Optional[bool] = None) -> Any:
        res = self.client.add_endpoint(
            name=name, url=url, api_key=api_key,
            park_token=park_token,
            scrape_metrics=scrape_metrics,
            service=service, auto_name=auto_name,
        )
        self.refresh()
        created = res.get("created") if isinstance(res, dict) else None
        if isinstance(created, list) and len(created) > 1:
            return [ep for c in created if (ep := self.reg.get(c.get("id", ""))) is not None]
        ep_id = res.get("id", "") if isinstance(res, dict) else ""
        return self.reg.get(ep_id) or self.reg.get_by_name(name)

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

    def reset_endpoint_tokens(self, ep_id: str) -> None:
        self.client.reset_endpoint_tokens(ep_id)
        self.refresh()

    def reset_model_tokens(self, model: str) -> None:
        self.client.reset_model_tokens(model)
        self.refresh()

    def reset_all_tokens(self) -> None:
        self.client.reset_all_tokens()
        self.refresh()

    def token_stats(self, model: Optional[str] = None) -> dict:
        return self.client.token_stats(model=model)

    def update_settings(self, values: dict) -> None:
        self.client.update_settings(values)
        self.refresh()

    def shutdown_daemon(self) -> None:
        self.client.shutdown()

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
