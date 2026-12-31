"""Shared control-plane operations for the management API and web BFF.

Both the TUI-facing management API and the browser-facing web server call this
service. It is the single place that validates and applies mutations, so the
two frontends cannot drift apart.
"""

from __future__ import annotations

import asyncio
import os
import time

from . import __version__
from .checker import Checker
from .control import ControlError
from .endpoints import (ENDPOINT_SERVICES, MIN_PROXY_SOCK_READ_S,
                        MIN_PROXY_TOTAL_S, UNAVAILABLE_MODEL_POLICIES,
                        Registry, apply_endpoint_update, prepare_endpoint_specs)
from .logbuf import LogBuffer
from .park import ParkError, park_model as run_park
from .proxy import Proxy
from .stats import Stats


class ControlService:
    def __init__(self, registry: Registry, stats: Stats, proxy: Proxy,
                 checker: Checker, log_buffer: LogBuffer,
                 shutdown_event: asyncio.Event) -> None:
        self.registry = registry
        self.stats = stats
        self.proxy = proxy
        self.checker = checker
        self.log_buffer = log_buffer
        self.shutdown_event = shutdown_event

    # ---- health / state ----
    def health(self) -> dict:
        reg = self.registry
        return {
            "status": "ok",
            "version": __version__,
            "pid": os.getpid(),
            "uptime_s": int(self.stats.uptime),
            "proxy": {
                "host": reg.proxy_host,
                "port": reg.proxy_port,
                "url": f"http://{reg.proxy_host}:{reg.proxy_port}/v1",
            },
            "management": {
                "host": reg.management_host,
                "port": reg.management_port,
                "url": f"http://{reg.management_host}:{reg.management_port}/api/v1",
            },
            "web": {
                "host": reg.web_host,
                "port": reg.web_port,
                "url": f"http://{reg.web_host}:{reg.web_port}/",
                "require_token": reg.web_token_required,
            },
            "config_path": str(reg._path),
            "time": time.time(),
        }

    def state(self, access_limit: int = 200,
              include_detail: bool = False) -> dict:
        return {
            "health": self.health(),
            "registry": self.registry.snapshot(),
            "stats": self.stats.snapshot(access_limit,
                                         include_detail=include_detail),
        }

    # ---- endpoints ----
    def list_endpoints(self) -> dict:
        return {"endpoints": [e.to_snapshot()
                              for e in self.registry.ordered()]}

    def add_endpoint(self, data: dict) -> dict:
        try:
            raw_url = str(data.get("url", ""))
            raw_name = str(data.get("name", "") or "")
            auto_arg = data.get("auto_name")
            specs, auto_name = prepare_endpoint_specs(
                raw_url, raw_name,
                auto_name=(None if auto_arg is None else bool(auto_arg)),
            )
            api_key = str(data.get("api_key", "") or "")
            park_token = str(data.get("park_token", "") or "").strip()
            service = str(data.get("service", "auto") or "auto")
            if service not in ENDPOINT_SERVICES:
                raise ValueError(f"invalid service: {service!r}")
            scrape = bool(data.get("scrape_metrics", True))
            eps = self.registry.add_many(
                specs, api_key=api_key, park_token=park_token,
                scrape_metrics=scrape, service=service, auto_name=auto_name,
            )
            self.checker.on_endpoints_changed()
            if len(eps) == 1:
                return eps[0].to_snapshot()
            snaps = [e.to_snapshot() for e in eps]
            return {**snaps[0], "created": snaps, "count": len(snaps)}
        except ValueError as e:
            raise ControlError(str(e), status=400,
                               code="invalid_endpoint") from e

    def update_endpoint(self, ep_id: str, data: dict) -> dict:
        ep = self.registry.get(ep_id)
        if ep is None:
            raise ControlError("endpoint not found", status=404,
                               code="not_found")
        try:
            apply_endpoint_update(ep, data)
            self.registry.save()
            self.checker.on_endpoints_changed()
            return ep.to_snapshot()
        except ValueError as e:
            raise ControlError(str(e), status=400,
                               code="invalid_endpoint") from e

    def delete_endpoint(self, ep_id: str) -> dict:
        if not self.registry.remove(ep_id):
            raise ControlError("endpoint not found", status=404,
                               code="not_found")
        self.checker.on_endpoints_changed()
        return {"removed": ep_id}

    def move_endpoint(self, ep_id: str, delta: int) -> dict:
        if self.registry.get(ep_id) is None:
            raise ControlError("endpoint not found", status=404,
                               code="not_found")
        self.registry.move(ep_id, delta)
        return self.list_endpoints()

    def reset_endpoint_tokens(self, ep_id: str) -> dict:
        ep = self.registry.get(ep_id)
        if ep is None:
            raise ControlError("endpoint not found", status=404,
                               code="not_found")
        self.registry.reset_endpoint_tokens(ep_id)
        return ep.to_snapshot()

    # ---- models ----
    def move_model(self, model: str, delta: int) -> dict:
        if not model:
            raise ControlError("model is required", status=400,
                               code="invalid_model")
        self.registry.move_model(model, delta)
        return {
            "model_order": list(self.registry.model_order),
            "ordered_models": self.registry.ordered_models(),
        }

    def set_default_model(self, model: object) -> dict:
        """Set the default model. None or a blank string clears it.

        A non-string is rejected. Callers that omit the field entirely should
        raise before calling this, so a missing key is not a clear.
        """
        if model is None:
            cleaned = None
        elif isinstance(model, str):
            cleaned = model.strip() or None
        else:
            raise ValueError("model must be a string or null")
        self.registry.default_model = cleaned
        self.registry.save()
        return {"default_model": cleaned}

    def park_model(self, model: str) -> dict:
        """Shed the model's ranks. The model stays in the registry."""
        try:
            return run_park(self.registry, model)
        except ParkError as e:
            raise ControlError(str(e), status=e.status or 502,
                               code=e.code) from e

    def set_model_enabled(self, model: str, enabled: bool) -> dict:
        model = (model or "").strip()
        if not model:
            raise ControlError("model is required", status=400,
                               code="invalid_model")
        self.registry.set_model_enabled(model, bool(enabled))
        return {
            "model": model,
            "enabled": not self.registry.model_disabled(model),
            "disabled_models": list(self.registry.disabled_models),
            "ordered_models": self.registry.ordered_models(),
            "model_order": list(self.registry.model_order),
            "default_model": self.registry.default_model,
        }

    def reset_model_tokens(self, model: str) -> dict:
        model = (model or "").strip()
        if not model:
            raise ControlError("model is required", status=400,
                               code="invalid_model")
        self.registry.reset_model_tokens(model)
        return {
            "model": model,
            "tokens_generated": self.registry.model_tokens_generated(model),
        }

    def token_stats(self, model: str | None = None) -> dict:
        return self.registry.token_stats_snapshot(model=model)

    def reset_all_tokens(self) -> dict:
        self.registry.reset_all_tokens()
        return self.registry.token_stats_snapshot()

    # ---- settings ----
    def update_settings(self, data: dict) -> dict:
        reg = self.registry
        try:
            if "unavailable_model_policy" in data:
                policy = str(data["unavailable_model_policy"])
                if policy not in UNAVAILABLE_MODEL_POLICIES:
                    raise ValueError(
                        f"invalid unavailable_model_policy: {policy!r}")
                reg.unavailable_model_policy = policy
            if "proxy_token" in data:
                reg.proxy_token = str(data["proxy_token"] or "")
            if "proxy_token_required" in data:
                reg.proxy_token_required = bool(data["proxy_token_required"])
            if "body_cap_enabled" in data:
                reg.body_cap_enabled = bool(data["body_cap_enabled"])
            if "max_body_mb" in data:
                mb = float(data["max_body_mb"])
                if mb < 0:
                    raise ValueError("max_body_mb must be >= 0")
                reg.max_body_mb = mb
            if "max_concurrent_audio" in data:
                n = int(data["max_concurrent_audio"])
                if n < 1:
                    raise ValueError("max_concurrent_audio must be >= 1")
                reg.max_concurrent_audio = n
            if "proxy_sock_read_s" in data:
                seconds = float(data["proxy_sock_read_s"])
                if seconds < MIN_PROXY_SOCK_READ_S:
                    raise ValueError(
                        f"proxy_sock_read_s must be >= {MIN_PROXY_SOCK_READ_S:g}")
                reg.proxy_sock_read_s = seconds
            if "proxy_total_s" in data:
                seconds = float(data["proxy_total_s"])
                if seconds < MIN_PROXY_TOTAL_S:
                    raise ValueError(
                        f"proxy_total_s must be >= {MIN_PROXY_TOTAL_S:g}")
                reg.proxy_total_s = seconds
            if "management_token" in data:
                reg.management_token = str(data["management_token"] or "")
            if "management_token_required" in data:
                reg.management_token_required = bool(
                    data["management_token_required"])
            if "web_token" in data:
                reg.web_token = str(data["web_token"] or "")
            if "web_token_required" in data:
                reg.web_token_required = bool(data["web_token_required"])
            if "web_secure_cookie" in data:
                reg.web_secure_cookie = bool(data["web_secure_cookie"])
            reg.save()
            # Apply body-cap / audio-concurrency changes to the live listener.
            self.proxy.update_limits()
            return reg.snapshot()
        except (ValueError, TypeError) as e:
            raise ControlError(str(e), status=400,
                               code="invalid_settings") from e

    # ---- probing ----
    async def check_now(self) -> dict:
        eps = [e for e in self.registry.ordered() if e.enabled]
        results = await asyncio.gather(
            *(self.checker._check(e) for e in eps), return_exceptions=True)
        out = []
        for ep, res in zip(eps, results):
            out.append({
                "id": ep.id,
                "name": ep.name,
                "online": ep.online,
                "last_error": ep.last_error,
                "models": list(ep.models),
                "error": None if not isinstance(res, Exception) else str(res),
            })
        return {"checked": out}

    # ---- access / logs ----
    def access(self, limit: int = 200, detail: bool = False) -> dict:
        records = self.stats.recent(limit)
        return {"access": [r.to_dict(include_detail=detail)
                           for r in records]}

    def access_detail(self, record_id: str) -> dict:
        rec = self.stats.get_record(record_id)
        if rec is None:
            raise ControlError("access record not found", status=404,
                               code="not_found")
        return rec.to_dict(include_detail=True)

    def logs(self, after: int = 0, limit: int = 500) -> dict:
        return self.log_buffer.since(after, limit)

    def shutdown(self) -> dict:
        self.shutdown_event.set()
        return {"status": "shutting_down"}
