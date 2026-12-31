"""Browser UI + BFF server.

Served by the daemon on a separate listener. The browser authenticates with a
web token, receives a signed HttpOnly session cookie and a CSRF token, and
talks only to ``/ui/api``. The management API token never reaches the browser.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from pathlib import Path
from typing import Optional

from aiohttp import ClientSession, ClientTimeout, web

from . import __version__
from .control import ControlError, connect_host
from .control_service import ControlService
from .web_auth import (SESSION_COOKIE, SESSION_TTL, LoginRateLimiter,
                       csrf_ok, make_session, session_matches_token,
                       verify_session)

log = logging.getLogger("llmodem.web")

WEBUI_DIR = Path(__file__).resolve().parent / "webui"
INDEX_FILE = WEBUI_DIR / "index.html"


def _error(message: str, *, status: int = 400,
           code: str = "bad_request") -> web.Response:
    return web.json_response({
        "error": {"message": message, "code": code},
    }, status=status)


class WebServer:
    def __init__(self, service: ControlService,
                 host: Optional[str] = None,
                 port: Optional[int] = None) -> None:
        self.service = service
        self.registry = service.registry
        self.host = host if host is not None else self.registry.web_host
        self.port = int(port if port is not None else self.registry.web_port)
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._chat_client: Optional[ClientSession] = None
        self._limiter = LoginRateLimiter()
        self._app = self._build_app()

    # ---- auth/session ----
    def _session(self, request: web.Request) -> Optional[dict]:
        payload = verify_session(
            request.cookies.get(SESSION_COOKIE),
            self.registry.ensure_web_session_secret())
        if not payload:
            return None
        if not session_matches_token(payload, self.registry.web_token):
            return None
        return payload

    def _new_session_response(self, request: web.Request,
                              payload: dict) -> web.Response:
        cookie, payload = make_session(
            self.registry.ensure_web_session_secret(),
            self.registry.web_token)
        resp = web.json_response({
            "authenticated": True,
            "require_token": self.registry.web_token_required,
            "csrf_token": payload["csrf"],
        })
        self._set_cookie(resp, cookie)
        return resp

    def _set_cookie(self, resp: web.StreamResponse, cookie: str) -> None:
        resp.set_cookie(
            SESSION_COOKIE, cookie, max_age=SESSION_TTL, path="/",
            httponly=True, samesite="Strict",
            secure=self.registry.web_secure_cookie)

    def _clear_cookie(self, resp: web.StreamResponse) -> None:
        resp.del_cookie(SESSION_COOKIE, path="/")

    @web.middleware
    async def _security_middleware(self, request: web.Request, handler):
        resp = await handler(request)
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if request.path.startswith("/static/"):
            resp.headers.setdefault("Cache-Control", "no-cache")
        return resp

    @web.middleware
    async def _auth_middleware(self, request: web.Request, handler):
        path = request.path
        if not path.startswith("/ui/api"):
            return await handler(request)
        if path in ("/ui/api/login", "/ui/api/session"):
            return await handler(request)
        payload = self._session(request)
        if payload is None:
            if self.registry.web_token_required:
                return _error("not authenticated", status=401,
                              code="not_authenticated")
            # Open/local mode: issue a session automatically. The browser will
            # normally call /session first to obtain the CSRF token.
            payload = self._session(request)
            if payload is None:
                cookie, new_payload = make_session(
                    self.registry.ensure_web_session_secret(),
                    self.registry.web_token)
                payload = new_payload
                resp = await handler(request) if not self._needs_csrf(request) \
                    else _error("missing CSRF token", status=403,
                                code="csrf_failed")
                if isinstance(resp, web.Response):
                    self._set_cookie(resp, cookie)
                return resp
        if self._needs_csrf(request) and not csrf_ok(
                payload, request.headers.get("X-CSRF-Token")):
            return _error("missing or invalid CSRF token", status=403,
                          code="csrf_failed")
        return await handler(request)

    @staticmethod
    def _needs_csrf(request: web.Request) -> bool:
        return request.method in ("POST", "PUT", "PATCH", "DELETE")

    def _build_app(self) -> web.Application:
        app = web.Application(client_max_size=8 * 1024 * 1024)
        app.middlewares.append(self._security_middleware)
        app.middlewares.append(self._auth_middleware)
        app.router.add_get("/ui/health", self._health)
        app.router.add_get("/ui/api/session", self._session_info)
        app.router.add_post("/ui/api/login", self._login)
        app.router.add_post("/ui/api/logout", self._logout)
        app.router.add_get("/ui/api/state", self._state)
        app.router.add_get("/ui/api/endpoints", self._endpoints)
        app.router.add_post("/ui/api/endpoints", self._add_endpoint)
        app.router.add_patch("/ui/api/endpoints/{ep_id}",
                             self._update_endpoint)
        app.router.add_delete("/ui/api/endpoints/{ep_id}",
                              self._delete_endpoint)
        app.router.add_post("/ui/api/endpoints/{ep_id}/move",
                            self._move_endpoint)
        app.router.add_post("/ui/api/endpoints/{ep_id}/reset-tokens",
                            self._reset_endpoint_tokens)
        app.router.add_post("/ui/api/models/move", self._move_model)
        app.router.add_post("/ui/api/models/park", self._park_model)
        app.router.add_post("/ui/api/models/enabled", self._model_enabled)
        app.router.add_post("/ui/api/models/reset-tokens",
                            self._reset_model_tokens)
        app.router.add_get("/ui/api/token-stats", self._token_stats)
        app.router.add_post("/ui/api/token-stats/reset",
                            self._reset_all_tokens)
        app.router.add_post("/ui/api/default-model", self._default_model)
        app.router.add_patch("/ui/api/settings", self._settings)
        app.router.add_post("/ui/api/check", self._check)
        app.router.add_get("/ui/api/access", self._access)
        app.router.add_get("/ui/api/access/{record_id}", self._access_detail)
        app.router.add_get("/ui/api/logs", self._logs)
        app.router.add_post("/ui/api/chat", self._chat)
        app.router.add_get("/", self._index)
        app.router.add_static("/static/", WEBUI_DIR, show_index=False)
        return app

    async def start(self) -> None:
        self.registry.ensure_web_session_secret()
        reg = self.registry
        sock_read = max(0.1, float(reg.proxy_sock_read_s))
        total = max(sock_read, float(reg.proxy_total_s))
        self._chat_client = ClientSession(timeout=ClientTimeout(
            total=total, connect=10, sock_read=sock_read))
        self._runner = web.AppRunner(self._app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        # Support port 0 in tests: expose the actual bound port.
        try:
            sockets = self._site._server.sockets  # type: ignore[union-attr]
            if sockets:
                actual = sockets[0].getsockname()[1]
                if self.port == 0:
                    self.registry.web_port = actual
                self.port = actual
        except Exception:  # noqa: BLE001
            pass
        log.info("web UI listening on http://%s:%s/", self.host, self.port)

    async def stop(self) -> None:
        if self._chat_client is not None:
            await self._chat_client.close()
            self._chat_client = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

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

    async def _index(self, request: web.Request) -> web.StreamResponse:
        if not INDEX_FILE.exists():
            return _error("web UI assets missing", status=500,
                          code="assets_missing")
        # Cache-bust static assets with the running package version so browser
        # upgrades never mix new index.html with cached older app.js/styles.css.
        html = INDEX_FILE.read_text(encoding="utf-8")
        html = html.replace(
            "/static/styles.css", f"/static/styles.css?v={__version__}"
        ).replace(
            "/static/app.js", f"/static/app.js?v={__version__}"
        )
        return web.Response(
            text=html,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response(self.service.health())

    async def _session_info(self, request: web.Request) -> web.Response:
        payload = self._session(request)
        if payload is not None:
            return web.json_response({
                "authenticated": True,
                "require_token": self.registry.web_token_required,
                "csrf_token": payload["csrf"],
            })
        if self.registry.web_token_required:
            return web.json_response({
                "authenticated": False,
                "require_token": True,
            })
        return self._new_session_response(request, {})

    async def _login(self, request: web.Request) -> web.Response:
        remote = str(request.remote or "local")
        if not self._limiter.allow(remote):
            return _error("too many login attempts", status=429,
                          code="rate_limited")
        try:
            data = await self._json(request)
        except ValueError as e:
            return _error(str(e), status=400, code="invalid_login")
        provided = str(data.get("token", "") or "")
        if self.registry.web_token_required:
            expected = self.registry.web_token
            if not expected or not hmac.compare_digest(
                    provided.encode("utf-8"), expected.encode("utf-8")):
                return _error("invalid web token", status=401,
                              code="invalid_token")
        self._limiter.reset(remote)
        return self._new_session_response(request, {})

    async def _logout(self, request: web.Request) -> web.Response:
        resp = web.json_response({"authenticated": False})
        self._clear_cookie(resp)
        return resp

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
            return web.json_response(self.service.move_endpoint(
                request.match_info["ep_id"], int(data.get("delta", 0))))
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
            return web.json_response(self.service.set_model_enabled(
                str(data.get("model", "")), bool(data.get("enabled", True))))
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

    async def _chat(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._json(request)
        except ValueError as e:
            return _error(str(e), status=400, code="invalid_chat")
        if not body.get("model"):
            return _error("model is required", status=400,
                          code="invalid_chat")
        reg = self.registry
        url = (f"http://{connect_host(reg.proxy_host)}:{reg.proxy_port}"
               "/v1/chat/completions")
        headers = {"Content-Type": "application/json"}
        if reg.proxy_token:
            headers["Authorization"] = f"Bearer {reg.proxy_token}"
        if self._chat_client is None:
            return _error("web server not started", status=503,
                          code="unavailable")
        # Keep the browser chat path on the same live timeout policy as the
        # proxy, including changes saved after the server started.
        sock_read = max(0.1, float(reg.proxy_sock_read_s))
        total = max(sock_read, float(reg.proxy_total_s))
        chat_timeout = ClientTimeout(total=total, connect=10,
                                     sock_read=sock_read)
        try:
            async with self._chat_client.post(
                    url, json=body, headers=headers,
                    timeout=chat_timeout) as up:
                ctype = up.headers.get("content-type", "application/json")
                if up.status != 200:
                    raw = await up.read()
                    return web.Response(status=up.status, body=raw,
                                        content_type=ctype.split(";")[0])
                if ctype.startswith("text/event-stream"):
                    resp = web.StreamResponse(
                        status=200,
                        headers={"Content-Type": "text/event-stream",
                                 "Cache-Control": "no-cache",
                                 "X-Accel-Buffering": "no"})
                    await resp.prepare(request)
                    try:
                        async for chunk in up.content.iter_any():
                            await resp.write(chunk)
                    except Exception:  # noqa: BLE001 - client may disconnect
                        pass
                    try:
                        await resp.write_eof()
                    except Exception:  # noqa: BLE001
                        pass
                    return resp
                raw = await up.read()
                return web.Response(status=200, body=raw,
                                    content_type=ctype.split(";")[0])
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("chat proxy error: %s", e)
            return _error(f"proxy error: {e}", status=502,
                          code="proxy_error")
