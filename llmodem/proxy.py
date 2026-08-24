"""Transparent OpenAI-compatible proxy: routes + falls back + records stats.

Exposes a local OpenAI API (default http://127.0.0.1:8000/v1) that forwards
requests to the highest-priority *online* endpoint that can serve the
requested model. Down endpoints never receive traffic. Unknown-model and
all-down behaviour is configured in Settings (offline_policy /
unknown_model_policy).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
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

# Outcomes from _resolve. "ok" / "fallback*" forward; the rest short-circuit.
_FORWARD = {"ok", "fallback", "fallback_notice"}


@dataclass
class RouteDecision:
    endpoint: Optional[Endpoint]
    serve_model: str
    note: str
    outcome: str  # ok | fallback | fallback_notice | offline_error | offline_message | unknown_error | no_endpoint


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
        # Generic pass-through: forward /v1/{tail} onto the chosen endpoint.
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

    def _pick_fallback_target(self, requested_model: Optional[str]) -> tuple[Optional[Endpoint], str, str]:
        """Choose an online endpoint + model for fallback. Never a down box."""
        reg = self.registry
        if reg.default_model:
            hosts = reg.find_online_endpoints_with_model(reg.default_model)
            if hosts:
                note = ""
                if requested_model and requested_model != reg.default_model:
                    note = f"fallback -> {reg.default_model}"
                return hosts[0], reg.default_model, note
        ep = reg.default_online_endpoint()
        if ep is None:
            return None, requested_model or "", "no online endpoints"
        ep_model = next((m for m in ep.models), None)
        if ep_model:
            note = ""
            if requested_model and requested_model != ep_model:
                note = f"fallback -> {ep_model}"
            return ep, ep_model, note
        if requested_model:
            return None, requested_model, "no online endpoint has a discovered model"
        return None, "", "no model available"

    def _resolve(self, requested_model: Optional[str]) -> RouteDecision:
        """Pick an online endpoint, or a configured short-circuit outcome."""
        reg = self.registry
        if requested_model:
            online = reg.find_online_endpoints_with_model(requested_model)
            if online:
                return RouteDecision(online[0], requested_model, "", "ok")
            known_offline = reg.find_endpoints_with_model(requested_model)
            if known_offline:
                return self._apply_offline_policy(requested_model)
            return self._apply_unknown_policy(requested_model)
        ep, serve, note = self._pick_fallback_target(None)
        if ep is None:
            return RouteDecision(None, serve, note or "no endpoints configured", "no_endpoint")
        return RouteDecision(ep, serve, note, "ok")

    def _apply_offline_policy(self, requested_model: str) -> RouteDecision:
        policy = self.registry.offline_policy
        names = ", ".join(e.name for e in self.registry.find_endpoints_with_model(requested_model))
        down_note = f"all endpoints serving '{requested_model}' are down ({names})"
        if policy == "fallback":
            ep, serve, note = self._pick_fallback_target(requested_model)
            if ep is None:
                return RouteDecision(None, requested_model, down_note + "; no online fallback",
                                     "offline_error")
            return RouteDecision(ep, serve, note or f"offline fallback -> {serve}", "fallback")
        if policy == "message":
            return RouteDecision(None, requested_model, down_note, "offline_message")
        return RouteDecision(None, requested_model, down_note, "offline_error")

    def _apply_unknown_policy(self, requested_model: str) -> RouteDecision:
        policy = self.registry.unknown_model_policy
        missing = f"model '{requested_model}' unavailable"
        if policy == "error":
            return RouteDecision(None, requested_model, missing, "unknown_error")
        ep, serve, note = self._pick_fallback_target(requested_model)
        if ep is None:
            return RouteDecision(None, requested_model, missing + "; no online fallback",
                                 "unknown_error")
        outcome = "fallback_notice" if policy == "fallback_notice" else "fallback"
        return RouteDecision(ep, serve, note or missing, outcome)

    async def _handle(self, request: web.Request, action: str) -> web.StreamResponse:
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
                payload = json.loads(body_bytes)
            except Exception:
                payload = None
        if isinstance(payload, dict):
            requested_model = payload.get("model") or None
            stream = bool(payload.get("stream"))

        decision = self._resolve(requested_model)
        start = time.time()

        if decision.outcome == "offline_message":
            text = (
                f"llmodem: all endpoints that serve '{requested_model}' are currently "
                f"down. No request was forwarded. Retry later, pick another model, "
                f"or press s and set “when endpoints are down” to reroute to the "
                f"default model."
            )
            if action in ("chat/completions", "completions"):
                self._record(requested_model, decision.serve_model, action, "(llmodem)",
                             200, time.time() - start, decision.note)
                return _notice_response(action, requested_model or "", text, stream)
            decision = RouteDecision(None, decision.serve_model, decision.note, "offline_error")

        if decision.outcome not in _FORWARD or decision.endpoint is None:
            status, code, err_type = _error_shape(decision.outcome)
            self._record(requested_model, decision.serve_model, action,
                         decision.endpoint.name if decision.endpoint else "(llmodem)",
                         status, time.time() - start, decision.note)
            return web.json_response({
                "error": {"message": f"llmodem: {decision.note}", "type": err_type,
                          "code": code,
                          "param": "model" if decision.outcome == "unknown_error" else None},
            }, status=status)

        ep = decision.endpoint
        serve_model = decision.serve_model or requested_model or ""

        if isinstance(payload, dict) and not is_form:
            out_payload = dict(payload)
            out_payload["model"] = serve_model
            if decision.outcome == "fallback_notice" and requested_model:
                out_payload = _with_fallback_notice(out_payload, requested_model, serve_model)
            body_bytes = json.dumps(out_payload).encode()

        return await self._forward(request, ep, action, serve_model,
                                   requested_model, body_bytes, decision.note)

    async def _forward(self, request: web.Request, ep: Endpoint, action: str,
                       serve_model: str, requested_model: Optional[str],
                       body_bytes: bytes, note: str) -> web.StreamResponse:
        start = time.time()
        target = _upstream_target(ep, action, request)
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
                    up_sse = (up.headers.get("content-type") or "").startswith(
                        "text/event-stream")
                    if up_sse:
                        resp = web.StreamResponse(status=200,
                                                  headers={"content-type": "text/event-stream"})
                        await resp.prepare(request)
                        async for chunk in up.content.iter_any():
                            await resp.write(chunk)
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


def _upstream_target(ep: Endpoint, action: str, request: web.Request) -> str:
    """Map a local /v1/... request onto the chosen endpoint's /v1 base.

    Named actions append their path suffix. Passthrough appends the captured
    `{tail}` so /v1/responses hits {base}/responses, not the bare /v1.
    """
    base = ep.client_base.rstrip("/")
    if action == "passthrough":
        tail = request.match_info.get("tail", "")
        path = f"{base}/{tail.lstrip('/')}" if tail else base
    else:
        path = f"{base}/{action}"
    qs = request.query_string
    return f"{path}?{qs}" if qs else path


def _error_shape(outcome: str) -> tuple[int, str, str]:
    if outcome == "unknown_error":
        return 404, "model_not_found", "invalid_request_error"
    if outcome == "offline_error":
        return 503, "endpoint_down", "routing_error"
    return 503, "no_endpoint", "routing_error"


def _with_fallback_notice(payload: dict, requested: str, served: str) -> dict:
    text = (
        f"[llmodem] Requested model '{requested}' is not available on any online "
        f"endpoint. This request is being served by '{served}' instead. "
        f"Adapt to that model's capabilities; do not assume '{requested}'."
    )
    out = dict(payload)
    msgs = out.get("messages")
    if isinstance(msgs, list):
        out["messages"] = [{"role": "system", "content": text}, *msgs]
    elif isinstance(out.get("prompt"), str):
        out["prompt"] = text + "\n\n" + out["prompt"]
    return out


def _notice_response(action: str, model: str, content: str, stream: bool) -> web.StreamResponse:
    """Synthetic 200 so chat UIs show a down-notice as assistant text."""
    created = int(time.time())
    if action == "completions":
        body = {
            "id": "llmodem-notice", "object": "text_completion", "created": created,
            "model": model,
            "choices": [{"index": 0, "text": content, "finish_reason": "stop"}],
        }
        if stream:
            return _sse_json_chunks([
                {"id": "llmodem-notice", "object": "text_completion", "created": created,
                 "model": model,
                 "choices": [{"index": 0, "text": content, "finish_reason": "stop"}]},
            ])
        return web.json_response(body)
    chunk_delta = {
        "id": "llmodem-notice", "object": "chat.completion.chunk", "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": content},
                     "finish_reason": None}],
    }
    chunk_stop = {
        "id": "llmodem-notice", "object": "chat.completion.chunk", "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    if stream:
        return _sse_json_chunks([chunk_delta, chunk_stop])
    return web.json_response({
        "id": "llmodem-notice", "object": "chat.completion", "created": created,
        "model": model,
        "choices": [{"index": 0,
                     "message": {"role": "assistant", "content": content},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    })


def _sse_json_chunks(objs: list[dict]) -> web.Response:
    lines = "".join(f"data: {json.dumps(o)}\n\n" for o in objs) + "data: [DONE]\n\n"
    return web.Response(status=200, text=lines, content_type="text/event-stream")
