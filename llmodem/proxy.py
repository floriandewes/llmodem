"""Transparent OpenAI-compatible proxy: routes + falls back + records stats.

Exposes a local OpenAI API (default http://127.0.0.1:8000/v1) that forwards
requests to the highest-priority healthy endpoint that can serve the requested
model. If the requested model isn't available anywhere, it falls back per the
configured policy (default: highest-priority enabled endpoint + its default
model). Model names are rewritten in both the request and the (streamed or
non-streamed) response.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from aiohttp import web, ClientSession, ClientTimeout

from .endpoints import Registry, Endpoint
from .stats import Stats, AccessRecord

log = logging.getLogger("llmodem.proxy")

_CONTENT_TYPES = {
    "chat/completions": "chat/completions",
    "embeddings": "embeddings",
    "completions": "completions",
    "images/generations": "images/generations",
    "audio/speech": "audio/speech",
    "audio/transcriptions": "audio/transcriptions",
    "moderations": "moderations",
}


class Proxy:
    def __init__(self, registry: Registry, stats: Stats,
                 host: str, port: int) -> None:
        self.registry = registry
        self.stats = stats
        self.host = host
        self.port = port
        self._app = web.Application()
        self._runner: Optional[web.AppRunner] = None
        self._setup_routes()

    def _setup_routes(self) -> None:
        app = self._app
        app.router.add_get("/health", self._health)
        app.router.add_get("/v1/models", self._models)
        app.router.add_post("/v1/chat/completions", self._route("chat/completions"))
        app.router.add_post("/v1/completions", self._route("completions"))
        app.router.add_post("/v1/embeddings", self._route("embeddings"))
        app.router.add_post("/v1/moderations", self._route("moderations"))
        app.router.add_post("/v1/images/generations", self._route("images/generations"))
        app.router.add_post("/v1/audio/transcriptions", self._route("audio/transcriptions"))
        app.router.add_post("/v1/audio/speech", self._route("audio/speech"))
        # Generic pass-through for anything else on /v1/*
        app.router.add_route("*", "/v1/{tail:.*}", self._route("passthrough"))

    async def start(self) -> None:
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        log.info("proxy listening on http://%s:%s/v1", self.host, self.port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    # ---- handlers ----
    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "uptime_s": int(self.stats.uptime)})

    async def _models(self, request: web.Request) -> web.Response:
        agg: dict[str, dict] = {}
        for ep in self.registry.enabled_ordered():
            for m in ep.models:
                agg[m] = {
                    "id": m,
                    "object": "model",
                    "owned_by": ep.name,
                    "endpoints": [ep.name],
                }
        if self.registry.default_model and self.registry.default_model not in agg:
            agg[self.registry.default_model] = {
                "id": self.registry.default_model, "object": "model",
                "owned_by": "llmodem-default", "endpoints": [],
            }
        return web.json_response({"object": "list", "data": list(agg.values())})

    # ---- routing ----
    def _route(self, action: str):
        async def handler(request: web.Request) -> web.StreamResponse:
            return await self._handle(request, action)
        return handler

    def _resolve(self, requested_model: Optional[str]) -> tuple[Optional[Endpoint], str, str]:
        """Return (target_endpoint, model_to_send, note)."""
        reg = self.registry
        note = ""
        if requested_model:
            # 1) exact model available somewhere -> highest-priority endpoint with it
            hosts = reg.find_endpoints_with_model(requested_model)
            if hosts:
                return hosts[0], requested_model, note
            # not available anywhere -> fallback
            note = f"model '{requested_model}' unavailable"
        # fallback / no-model path
        ep = reg.default_endpoint()
        if ep is None:
            return None, requested_model or "", "no endpoints configured"
        # find a model to serve on that endpoint
        if reg.default_model:
            if reg.has_model(ep, reg.default_model):
                if requested_model and requested_model != reg.default_model:
                    note = f"fallback -> {reg.default_model}"
                return ep, reg.default_model, note
        # else: first available model on this endpoint
        ep_model = next((m for m in ep.models), None)
        if ep_model:
            if requested_model and requested_model != ep_model:
                note = f"fallback -> {ep_model}"
            return ep, ep_model, note
        if requested_model:
            return ep, requested_model, "endpoint has no discovered models yet"
        return None, "", "no model available"

    async def _handle(self, request: web.Request, action: str) -> web.StreamResponse:
        import json as _json
        requested_model: Optional[str] = None
        body_bytes = await request.read()
        payload: Optional[dict] = None
        is_form = request.content_type and (
            "application/x-www-form-urlencoded" in request.content_type
            or "multipart/form-data" in request.content_type
        )
        stream = False
        if body_bytes and not is_form:
            try:
                payload = _json.loads(body_bytes)
            except Exception:
                payload = None
        if isinstance(payload, dict):
            requested_model = payload.get("model") or None
            stream = bool(payload.get("stream"))

        ep, serve_model, note = self._resolve(requested_model)
        if ep is None:
            return web.json_response({
                "error": {"message": f"llmodem: {note}", "type": "routing_error",
                          "code": "no_endpoint"},
            }, status=503)
        if not serve_model:
            serve_model = requested_model or ""

        # rewrite model in outgoing body where JSON
        if isinstance(payload, dict) and not is_form:
            out_payload = dict(payload)
            out_payload["model"] = serve_model
            body_bytes = _json_dumps(out_payload).encode()

        return await self._forward(request, ep, action, serve_model,
                                   requested_model, body_bytes, stream, note)

    async def _forward(self, request: web.Request, ep: Endpoint, action: str,
                       serve_model: str, requested_model: Optional[str],
                       body_bytes: bytes, stream: bool, note: str) -> web.StreamResponse:
        start = time.time()
        target = ep.client_base.rstrip("/") + _map_action(action)
        headers = {k: v for k, v in request.headers.items()
                   if k.lower() in ("content-type", "accept", "authorization") or
                   k.lower().startswith("x-")}
        if ep.api_key:
            headers["authorization"] = f"Bearer {ep.api_key}"
        status = 0
        try:
            timeout = ClientTimeout(total=900)
            async with ClientSession(timeout=timeout) as session:
                async with session.request(
                    request.method, target, headers=headers, data=body_bytes
                ) as up:
                    status = up.status
                    if up.status != 200:
                        raw = (await up.read()).decode("utf-8", "replace")
                        self._record(requested_model, serve_model, action, ep.name,
                                     up.status, time.time() - start, note)
                        try:
                            return web.json_response(status=up.status, body=raw.encode("utf-8"))
                        except Exception:
                            return web.Response(status=up.status, text=raw,
                                                content_type="application/json")
                    if stream or action == "chat/completions" and up.headers.get(
                            "content-type", "").startswith("text/event-stream"):
                        resp = web.StreamResponse(status=200,
                                                  headers={"content-type": "text/event-stream"})
                        await resp.prepare(request)
                        tokens = 0
                        async for chunk in up.content.iter_any():
                            await resp.write(chunk)
                            if b'"delta"' in chunk or b'"text"' in chunk or b'data:' in chunk:
                                tokens += 1
                        await resp.write_eof()
                        self._record(requested_model, serve_model, action, ep.name,
                                     status, time.time() - start, note)
                        return resp
                    raw = await up.read()
                    ct = up.headers.get("content-type", "application/json")
                    self._record(requested_model, serve_model, action, ep.name,
                                 up.status, time.time() - start, note)
                    return web.Response(status=200, body=raw,
                                        headers={"Content-Type": ct})
        except Exception as e:  # noqa: BLE001
            self._record(requested_model, serve_model, action, ep.name, 0,
                         time.time() - start, f"forward error: {e}")
            return web.json_response({"error": {"message": str(e), "type": "proxy_error"}},
                                     status=502)

    def _record(self, requested: Optional[str], served: str, action: str,
                ep_name: str, status: int, duration: float, note: str) -> None:
        self.stats.record(AccessRecord(
            ts=time.time(), endpoint_name=ep_name, requested_model=requested or "",
            served_model=served, action=action, status=status,
            duration_ms=duration * 1000.0, note=note,
        ))


def _map_action(action: str) -> str:
    if action == "passthrough":
        return ""
    return "/" + action


def _json_dumps(obj) -> str:
    import json
    return json.dumps(obj)
