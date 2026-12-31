"""Local management/control API for the llmodem daemon.

This is the control plane used by the Textual TUI (and the web BFF). It must
not be exposed to untrusted networks without a token: it can read API keys,
access logs, and mutate the whole configuration.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from aiohttp import web

from .control import ControlError
from .control_service import ControlService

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
    def __init__(self, service: ControlService,
                 host: Optional[str] = None,
                 port: Optional[int] = None) -> None:
        self.service = service
        self.registry = service.registry
        self.host = host if host is not None else self.registry.management_host
        self.port = int(port if port is not None
                        else self.registry.management_port)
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
        app.router.add_post("/api/v1/endpoints/{ep_id}/reset-tokens",
                            self._reset_endpoint_tokens)
        app.router.add_post("/api/v1/models/move", self._move_model)
        app.router.add_post("/api/v1/models/park", self._park_model)
        app.router.add_post("/api/v1/models/enabled", self._model_enabled)
        app.router.add_post("/api/v1/models/reset-tokens",
                            self._reset_model_tokens)
        app.router.add_get("/api/v1/token-stats", self._token_stats)
        app.router.add_post("/api/v1/token-stats/reset",
                            self._reset_all_tokens)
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

    def _service_error(self, e: ControlError) -> web.Response:
        return _error(str(e), status=e.status or 400,
                      code=e.code or "bad_request")

    # ---- handlers ----
    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response(self.service.health())

    async def _state(self, request: web.Request) -> web.Response:
        try:
            limit = max(0, int(request.query.get("access_limit", "200")))
        except ValueError:
            limit = 200
        include_detail = request.query.get("include_detail", "0") in (
            "1", "true", "yes")
        return web.json_response(self.service.state(limit, include_detail))

    async def _endpoints(self, request: web.Request) -> web.Response:
        return web.json_response(self.service.list_endpoints())

    async def _add_endpoint(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
            return web.json_response(self.service.add_endpoint(data),
                                     status=201)
        except ValueError as e:
            return _error(str(e), status=400, code="invalid_endpoint")
        except ControlError as e:
            return self._service_error(e)

    async def _update_endpoint(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
            return web.json_response(self.service.update_endpoint(
                request.match_info["ep_id"], data))
        except ValueError as e:
            return _error(str(e), status=400, code="invalid_endpoint")
        except ControlError as e:
            return self._service_error(e)

    async def _delete_endpoint(self, request: web.Request) -> web.Response:
        try:
            return web.json_response(self.service.delete_endpoint(
                request.match_info["ep_id"]))
        except ControlError as e:
            return self._service_error(e)

    async def _move_endpoint(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
            delta = int(data.get("delta", 0))
            return web.json_response(self.service.move_endpoint(
                request.match_info["ep_id"], delta))
        except (ValueError, TypeError) as e:
            return _error(str(e), status=400, code="invalid_delta")
        except ControlError as e:
            return self._service_error(e)

    async def _reset_endpoint_tokens(self, request: web.Request) -> web.Response:
        try:
            return web.json_response(self.service.reset_endpoint_tokens(
                request.match_info["ep_id"]))
        except ControlError as e:
            return self._service_error(e)

    async def _reset_model_tokens(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
            return web.json_response(self.service.reset_model_tokens(
                str(data.get("model", ""))))
        except (ValueError, TypeError) as e:
            return _error(str(e), status=400, code="invalid_model")
        except ControlError as e:
            return self._service_error(e)

    async def _token_stats(self, request: web.Request) -> web.Response:
        model = request.query.get("model") or None
        return web.json_response(self.service.token_stats(model=model))

    async def _reset_all_tokens(self, request: web.Request) -> web.Response:
        return web.json_response(self.service.reset_all_tokens())

    async def _move_model(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
            return web.json_response(self.service.move_model(
                str(data.get("model", "")), int(data.get("delta", 0))))
        except (ValueError, TypeError) as e:
            return _error(str(e), status=400, code="invalid_model")
        except ControlError as e:
            return self._service_error(e)

    async def _park_model(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
            result = await asyncio.to_thread(
                self.service.park_model, str(data.get("model", "")))
            return web.json_response(result)
        except ValueError as e:
            return _error(str(e), status=400, code="invalid_model")
        except ControlError as e:
            return self._service_error(e)

    async def _model_enabled(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
            enabled = data.get("enabled", True)
            return web.json_response(self.service.set_model_enabled(
                str(data.get("model", "")), bool(enabled)))
        except (ValueError, TypeError) as e:
            return _error(str(e), status=400, code="invalid_model")
        except ControlError as e:
            return self._service_error(e)

    async def _default_model(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
            if "model" not in data:
                raise ValueError("model is required")
            return web.json_response(self.service.set_default_model(
                data.get("model")))
        except ValueError as e:
            return _error(str(e), status=400, code="invalid_model")
        except ControlError as e:
            return self._service_error(e)

    async def _settings(self, request: web.Request) -> web.Response:
        try:
            data = await self._json(request)
            return web.json_response(self.service.update_settings(data))
        except ValueError as e:
            return _error(str(e), status=400, code="invalid_settings")
        except ControlError as e:
            return self._service_error(e)

    async def _check(self, request: web.Request) -> web.Response:
        return web.json_response(await self.service.check_now())

    async def _access(self, request: web.Request) -> web.Response:
        try:
            limit = max(0, int(request.query.get("limit", "200")))
        except ValueError:
            limit = 200
        include_detail = request.query.get("detail", "0") in (
            "1", "true", "yes")
        return web.json_response(self.service.access(limit, include_detail))

    async def _access_detail(self, request: web.Request) -> web.Response:
        try:
            return web.json_response(self.service.access_detail(
                request.match_info["record_id"]))
        except ControlError as e:
            return self._service_error(e)

    async def _logs(self, request: web.Request) -> web.Response:
        try:
            after = max(0, int(request.query.get("after", "0")))
            limit = max(0, int(request.query.get("limit", "500")))
        except ValueError:
            after, limit = 0, 500
        return web.json_response(self.service.logs(after, limit))

    async def _shutdown(self, request: web.Request) -> web.Response:
        return web.json_response(self.service.shutdown())
