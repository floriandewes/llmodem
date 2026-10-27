"""Local management/control API for the llmodem daemon.

This is the control plane used by the Textual TUI (and later the web UI). It
must not be exposed to untrusted networks without a token: it can read API
keys, access logs, and mutate the whole configuration.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from aiohttp import web

from .checker import Checker
from .endpoints import (ENDPOINT_SERVICES, UNAVAILABLE_MODEL_POLICIES,
                        Registry, normalize_url, suggest_name)
from .logbuf import LogBuffer
from .proxy import Proxy
from .stats import Stats

log = logging.getLogger("llmodem.management")


def _error(message: str, *, status: int = 400,
           code: str = "bad_request") -> web.Response:
    return web.json_response({
        "error": {"message": message, "code": code},
    }, status=status)


def _token_ok(request: web.Request, token: str) -> bool:
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        if auth[7:].strip() == token:
            return True
    return (request.headers.get("X-Api-Token", "").strip() == token
            or request.headers.get("X-Api-Key", "").strip() == token)


class ManagementServer:
    def __init__(self, registry: Registry, stats: Stats, proxy: Proxy,
                 checker: Checker, log_buffer: LogBuffer,
                 shutdown_event: asyncio.Event,
                 host: Optional[str] = None,
                 port: Optional[int] = None) -> None:
        self.registry = registry
        self.stats = stats
        self.proxy = proxy
        self.checker = checker
        self.log_buffer = log_buffer
        self.shutdown_event = shutdown_event
        self.host = host if host is not None else registry.management_host
        self.port = int(port if port is not None else registry.management_port)
        self._runner: Optional[web.AppRunner] = None
        self._app = self._build_app()

    # ---- auth ----
    def _auth_ok(self, request: web.Request) -> bool:
        if not self.registry.management_token_required:
            return True
        token = self.registry.management_token
        return bool(token) and _token_ok(request, token)

    def _build_app(self) -> web.Application:
        app = web.Application(client_max_size=4 * 1024 * 1024)
        app.router.add_get("/api/v1/health", self._health)
        app.router.add_get("/api/v1/state", self._state)
        app.router.add_get("/api/v1/endpoints", self._endpoints)
        app.router.add_post("/api/v1/endpoints", self._add_endpoint)
        app.router.add_patch("/api/v1/endpoints/{ep_id}", self._update_endpoint)
        app.router.add_delete("/api/v1/endpoints/{ep_id}", self._delete_endpoint)
        app.router.add_post("/api/v1/endpoints/{ep_id}/move",
                            self._move_endpoint)
        app.router.add_post("/api/v1/models/move", self._move_model)
        app.router.add_post("/api/v1/default-model", self._default_model)
        app.router.add_patch("/api/v1/settings", self._settings)
        app.router.add_post("/api/v1/check", self._check)
        app.router.add_get("/api/v1/access", self._access)
        app.router.add_get("/api/v1/access/{record_id}", self._access_detail)
        app.router.add_get("/api/v1/logs", self._logs)
        app.router.add_post("/api/v1/shutdown", self._shutdown)
        app.middlewares.append(self._auth_middleware)
        return app

    @web.middleware
    async def _auth_middleware(self, request: web.Request, handler):
        # /health is intentionally ungated so liveness checks and the TUI's
        # "is a daemon already running?" probe work without a token.
        if request.path == "/api/v1/health":
            return await handler(request)
        if not request.path.startswith("/api/v1"):
            return await handler(request)
        if not self._auth_ok(request):
            return _error("missing or invalid management token",
                          status=401, code="invalid_token")
        return await handler(request)

    async def start(self) -> None:
        # The TUI polls /state every 2 s; per-request access logs would flood
        # the debug panel. Application logs are still captured in the buffer.
        self._runner = web.AppRunner(self._app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        log.info("management API listening on http://%s:%s/api/v1",
                 self.host, self.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # ---- helpers ----
    async def _json(self, request: web.Request) -> dict:
        try:
            data = await request.json()
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"invalid JSON body: {e}") from e
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _health_payload(self) -> dict:
        import os
        import time
        from . import __version__
        return {
            "status": "ok",
            "version": __version__,
            "pid": os.getpid(),
            "uptime_s": int(self.stats.uptime),
            "proxy": {
                "host": self.registry.proxy_host,
                "port": self.registry.proxy_port,
                "url": f"http://{self.registry.proxy_host}:{self.registry.proxy_port}/v1",
            },
            "management": {
                "host": self.host,
                "port": self.port,
                "url": f"http://{self.host}:{self.port}/api/v1",
            },
            "config_path": str(self.registry._path),
            "time": time.time(),
        }

    # ---- handlers ----
    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response(self._health_payload())

    async def _state(self, request: web.Request) -> web.Response:
        try:
            limit = max(0, int(request.query.get("access_limit", "200")))
        except ValueError:
            limit = 200
        include_detail = request.query.get("include_detail", "0") in (
            "1", "true", "yes")
        return web.json_response({
            "health": self._health_payload(),
            "registry": self.registry.snapshot(),
            "stats": self.stats.snapshot(limit, include_detail=include_detail),
        })

    async def _endpoints(self, request: web.Request) -> web.Response:
        return web.json_response({
            "endpoints": [e.to_snapshot() for e in self.registry.ordered()],
        })

    async def _add_endpoint(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
            url = normalize_url(str(data.get("url", "")))
            name = str(data.get("name", "")).strip() or suggest_name(url)
            api_key = str(data.get("api_key", "") or "")
            service = str(data.get("service", "auto") or "auto")
            if service not in ENDPOINT_SERVICES:
                raise ValueError(f"invalid service: {service!r}")
            scrape = bool(data.get("scrape_metrics", True))
            ep = self.registry.add(name, url, api_key)
            ep.extra["scrape_metrics"] = scrape
            ep.service = service
            self.registry.save()
            self.checker.on_endpoints_changed()
            return web.json_response(ep.to_snapshot(), status=201)
        except ValueError as e:
            return _error(str(e), status=400, code="invalid_endpoint")

    async def _update_endpoint(self, request: web.Request) -> web.Response:
        ep = self.registry.get(request.match_info["ep_id"])
        if ep is None:
            return _error("endpoint not found", status=404, code="not_found")
        try:
            data = await self._json(request)
            if "name" in data:
                name = str(data["name"]).strip()
                if name:
                    ep.name = name
            if "url" in data:
                ep.base_url = normalize_url(str(data["url"]))
            if "base_url" in data:
                ep.base_url = normalize_url(str(data["base_url"]))
            if "api_key" in data:
                ep.api_key = str(data["api_key"] or "")
            if "enabled" in data:
                ep.enabled = bool(data["enabled"])
            if "service" in data:
                service = str(data["service"] or "auto")
                if service not in ENDPOINT_SERVICES:
                    raise ValueError(f"invalid service: {service!r}")
                ep.service = service
            if "scrape_metrics" in data:
                ep.extra["scrape_metrics"] = bool(data["scrape_metrics"])
            self.registry.save()
            self.checker.on_endpoints_changed()
            return web.json_response(ep.to_snapshot())
        except ValueError as e:
            return _error(str(e), status=400, code="invalid_endpoint")

    async def _delete_endpoint(self, request: web.Request) -> web.Response:
        ep_id = request.match_info["ep_id"]
        if not self.registry.remove(ep_id):
            return _error("endpoint not found", status=404, code="not_found")
        self.checker.on_endpoints_changed()
        return web.json_response({"removed": ep_id})

    async def _move_endpoint(self, request: web.Request) -> web.Response:
        ep_id = request.match_info["ep_id"]
        try:
            data = await self._json(request)
            delta = int(data.get("delta", 0))
        except (ValueError, TypeError) as e:
            return _error(str(e), status=400, code="invalid_delta")
        if self.registry.get(ep_id) is None:
            return _error("endpoint not found", status=404, code="not_found")
        self.registry.move(ep_id, delta)
        return web.json_response({
            "endpoints": [e.to_snapshot() for e in self.registry.ordered()],
        })

    async def _move_model(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
            model = str(data.get("model", ""))
            delta = int(data.get("delta", 0))
            if not model:
                raise ValueError("model is required")
        except (ValueError, TypeError) as e:
            return _error(str(e), status=400, code="invalid_model")
        self.registry.move_model(model, delta)
        return web.json_response({
            "model_order": list(self.registry.model_order),
            "ordered_models": self.registry.ordered_models(),
        })

    async def _default_model(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
            model = str(data.get("model", "")).strip()
            if not model:
                raise ValueError("model is required")
        except ValueError as e:
            return _error(str(e), status=400, code="invalid_model")
        self.registry.default_model = model
        self.registry.save()
        return web.json_response({"default_model": model})

    async def _settings(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
        except ValueError as e:
            return _error(str(e), status=400, code="invalid_settings")
        reg = self.registry
        try:
            if "unavailable_model_policy" in data:
                policy = str(data["unavailable_model_policy"])
                if policy not in UNAVAILABLE_MODEL_POLICIES:
                    raise ValueError(f"invalid unavailable_model_policy: {policy!r}")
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
            if "management_token" in data:
                reg.management_token = str(data["management_token"] or "")
            if "management_token_required" in data:
                reg.management_token_required = bool(
                    data["management_token_required"])
            reg.save()
            # Apply body-cap / audio-concurrency changes to the live listener.
            self.proxy.update_limits()
            return web.json_response(reg.snapshot())
        except (ValueError, TypeError) as e:
            return _error(str(e), status=400, code="invalid_settings")

    async def _check(self, request: web.Request) -> web.Response:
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
        return web.json_response({"checked": out})

    async def _access(self, request: web.Request) -> web.Response:
        try:
            limit = max(0, int(request.query.get("limit", "200")))
        except ValueError:
            limit = 200
        include_detail = request.query.get("detail", "0") in (
            "1", "true", "yes")
        records = self.stats.recent(limit)
        return web.json_response({
            "access": [r.to_dict(include_detail=include_detail)
                       for r in records],
        })

    async def _access_detail(self, request: web.Request) -> web.Response:
        rec = self.stats.get_record(request.match_info["record_id"])
        if rec is None:
            return _error("access record not found", status=404,
                          code="not_found")
        return web.json_response(rec.to_dict(include_detail=True))

    async def _logs(self, request: web.Request) -> web.Response:
        try:
            after = max(0, int(request.query.get("after", "0")))
            limit = max(0, int(request.query.get("limit", "500")))
        except ValueError:
            after, limit = 0, 500
        return web.json_response(self.log_buffer.since(after, limit))

    async def _shutdown(self, request: web.Request) -> web.Response:
        self.shutdown_event.set()
        return web.json_response({"status": "shutting_down"})
