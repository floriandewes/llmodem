"""Transparent OpenAI-compatible proxy: routes + falls back + records stats.

Exposes a local OpenAI API (default http://127.0.0.1:8000/v1) that forwards
requests to the highest-priority *online* endpoint that can serve the
requested model. Down endpoints never receive traffic. Unknown-model and
all-down behaviour is configured in Settings (offline_policy /
unknown_model_policy).

Routing is **load-aware** within the eligible set: among online endpoints
that have the requested model we prefer lowest queue, then lowest running,
then the existing priority order. If the chosen online endpoint 5xxs or times
out, we make **one** retry to the next eligible online host with the same
body, then apply `offline_policy` if that also fails.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from aiohttp import web, ClientSession, ClientTimeout

from .endpoints import Registry, Endpoint
from .stats import Stats, AccessRecord

log = logging.getLogger("llmodem.proxy")

# Outcomes from _resolve. "ok" / "fallback*" forward; the rest short-circuit.
_FORWARD = {"ok", "fallback", "fallback_notice"}

# Upper bound on forwarding attempts for one request. "One retry, same request
# body, is enough" — so at most the first candidate plus one failover.
_MAX_ATTEMPTS = 2


class _UpstreamFailed(Exception):
    """The upstream attempt failed (5xx, timeout, or transport error).

    Raised by the forwarding path so the handler can fail over to the next
    eligible online endpoint before applying `offline_policy`. A 4xx upstream
    response is *not* a failure — it is relayed to the client verbatim.
    """


@dataclass
class RouteDecision:
    endpoint: Optional[Endpoint]
    serve_model: str
    note: str
    outcome: str  # ok | fallback | fallback_notice | offline_error | offline_message | unknown_error | no_endpoint
    # Eligible online endpoints (load-sorted) for failover. Non-empty only on
    # the direct-match path; the fallback path carries a single endpoint.
    candidates: list[Endpoint] = field(default_factory=list)


class Proxy:
    def __init__(self, registry: Registry, stats: Stats,
                 host: str, port: int) -> None:
        self.registry = registry
        self.stats = stats
        self.host = host
        self.port = port
        self._app = web.Application()
        self._runner: Optional[web.AppRunner] = None
        # One aiohttp.ClientSession for the process lifetime, created lazily in
        # start() (needs a running loop) and closed on stop().
        self._session: Optional[ClientSession] = None
        # The HTTP server runs on its OWN thread + event loop, isolated from the
        # caller's loop (the Textual TUI loop in app.py). See start().
        self._thread: Optional[threading.Thread] = None
        self._srv_loop: Optional[asyncio.AbstractEventLoop] = None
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
        """Start the HTTP server on a dedicated background thread + event loop.

        The caller's loop (the Textual TUI loop in app.py) is shared by TUI
        rendering, the checker's HTTP probes, and any other app work. Any stall
        there would delay in-flight SSE relays to a client and surface as a
        dropped / "truncated" stream on the client side (seen end-to-end as
        "Response truncated — stream ended before completion"). Serving on its
        own loop in a dedicated thread isolates SSE relay I/O from all of it.
        """
        caller_loop = asyncio.get_running_loop()
        started: asyncio.Future = caller_loop.create_future()
        self._start_fut = started

        def _serve_main() -> None:
            srv_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(srv_loop)
            self._srv_loop = srv_loop
            try:
                async def _bring_up() -> None:
                    self._session = ClientSession(timeout=ClientTimeout(
                        total=900, connect=10, sock_read=120))
                    self._runner = web.AppRunner(self._app)
                    await self._runner.setup()
                    site = web.TCPSite(self._runner, self.host, self.port)
                    await site.start()
                    log.info("proxy listening on http://%s:%s/v1", self.host, self.port)
                try:
                    srv_loop.run_until_complete(_bring_up())
                except Exception as e:  # noqa: BLE001 - startup failure
                    caller_loop.call_soon_threadsafe(started.set_exception, e)
                    return
                caller_loop.call_soon_threadsafe(started.set_result, None)
                srv_loop.run_forever()
            finally:
                # stop() triggers loop.stop() from another thread; once
                # run_forever() returns we tear the server down on this loop.
                try:
                    if self._runner is not None:
                        srv_loop.run_until_complete(self._runner.cleanup())
                except Exception:  # noqa: BLE001
                    pass
                try:
                    if self._session is not None:
                        srv_loop.run_until_complete(self._session.close())
                except Exception:  # noqa: BLE001
                    pass
                try:
                    srv_loop.close()
                except Exception:  # noqa: BLE001
                    pass

        self._thread = threading.Thread(
            target=_serve_main, name="llmodem-proxy", daemon=True)
        self._thread.start()
        await started

    async def stop(self) -> None:
        srv_loop = self._srv_loop
        if srv_loop is not None and srv_loop.is_running():
            srv_loop.call_soon_threadsafe(srv_loop.stop)
        thread = self._thread
        if thread is not None:
            thread.join(timeout=10)
        self._thread = None
        self._srv_loop = None
        self._runner = None
        self._session = None

    # ---- handlers ----
    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "uptime_s": int(self.stats.uptime)})

    async def _models(self, request: web.Request) -> web.Response:
        # Accumulate endpoint names per model id (no more last-writer-wins).
        agg: dict[str, dict] = {}
        for ep in self.registry.enabled_ordered():
            for m in ep.models:
                entry = agg.setdefault(m, {
                    "id": m, "object": "model", "owned_by": "", "endpoints": [],
                })
                if ep.name not in entry["endpoints"]:
                    entry["endpoints"].append(ep.name)
        for entry in agg.values():
            entry["owned_by"] = ", ".join(entry["endpoints"]) or "llmodem"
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

    def _load_key(self, ep: Endpoint) -> tuple[float, float, int]:
        """Sort key for load-aware pick: (queue, running, priority order).

        Missing queue/running (no /metrics) sorts last via +inf so hosts we
        have load data for are preferred; the existing priority `order` is the
        final tiebreak.
        """
        m = ep.metrics.get("metrics") or {}
        q = m.get("queue")
        r = m.get("running")
        return ((q if q is not None else float("inf")),
                (r if r is not None else float("inf")),
                ep.order)

    def _eligible_online(self, model: str) -> list[Endpoint]:
        """Online endpoints serving `model`, sorted lowest-load-first."""
        eps = self.registry.find_online_endpoints_with_model(model)
        return sorted(eps, key=self._load_key)

    def _pick_fallback_target(self, requested_model: Optional[str]) -> tuple[Optional[Endpoint], str, str]:
        """Choose an online endpoint + model for fallback. Never a down box."""
        reg = self.registry
        if reg.model_fallback_enabled:
            return self._pick_chain_fallback(requested_model)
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

    def _pick_chain_fallback(self, requested_model: Optional[str]) -> tuple[Optional[Endpoint], str, str]:
        """Resolve a fallback target through the ordered model-fallback chain.

        Tries the default model first, then the remaining reachable models in
        the user's model order (MODELS window order), serving the first one
        that has an online endpoint. Never returns a down box.
        """
        reg = self.registry
        for m in reg.fallback_model_order():
            hosts = reg.find_online_endpoints_with_model(m)
            if hosts:
                note = ""
                if requested_model and requested_model != m:
                    note = f"fallback -> {m}"
                return hosts[0], m, note
        if requested_model:
            return None, requested_model, "no online fallback model"
        return None, "", "no model available"

    def _resolve(self, requested_model: Optional[str]) -> RouteDecision:
        """Pick an online endpoint, or a configured short-circuit outcome."""
        reg = self.registry
        if requested_model:
            candidates = self._eligible_online(requested_model)
            if candidates:
                return RouteDecision(candidates[0], requested_model, "", "ok",
                                     candidates=candidates)
            known_offline = reg.find_endpoints_with_model(requested_model)
            if known_offline:
                return self._apply_offline_policy(requested_model)
            return self._apply_unknown_policy(requested_model)
        ep, serve, note = self._pick_fallback_target(None)
        if ep is None:
            return RouteDecision(None, serve, note or "no endpoints configured", "no_endpoint")
        return RouteDecision(ep, serve, note, "ok")

    def _apply_offline_policy(self, requested_model: str,
                              runtime_note: Optional[str] = None) -> RouteDecision:
        policy = self.registry.offline_policy
        if runtime_note:
            down_note = runtime_note
        else:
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
        is_form = bool(request.content_type and (
            "application/x-www-form-urlencoded" in request.content_type
            or "multipart/form-data" in request.content_type
        ))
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
        return await self._run(decision, request, action, requested_model,
                               payload, is_form, stream, body_bytes)

    async def _run(self, decision: RouteDecision, request: web.Request,
                   action: str, requested_model: Optional[str],
                   payload: Optional[dict], is_form: bool, stream: bool,
                   body_bytes: bytes) -> web.StreamResponse:
        """Execute a resolved decision: short-circuit or forward (with failover)."""
        if decision.outcome == "offline_message":
            text = (
                f"llmodem: all endpoints that serve '{requested_model}' are currently "
                f"down. No request was forwarded. Retry later, pick another model, "
                f"or press s and set “when endpoints are down” to reroute to the "
                f"default model."
            )
            if action in ("chat/completions", "completions"):
                self._record(requested_model, decision.serve_model, action, "(llmodem)",
                             200, 0.0, decision.note,
                             prompt=self._prompt_preview(payload))
                return _notice_response(action, requested_model or "", text, stream)
            decision = RouteDecision(None, decision.serve_model, decision.note,
                                     "offline_error")

        if decision.outcome not in _FORWARD or decision.endpoint is None:
            status, code, err_type = _error_shape(decision.outcome)
            self._record(requested_model, decision.serve_model, action,
                         decision.endpoint.name if decision.endpoint else "(llmodem)",
                         status, 0.0, decision.note,
                         prompt=self._prompt_preview(payload))
            return web.json_response({
                "error": {"message": f"llmodem: {decision.note}", "type": err_type,
                          "code": code,
                          "param": "model" if decision.outcome == "unknown_error" else None},
            }, status=status)

        serve_model = decision.serve_model or requested_model or ""
        note = decision.note
        prompt = self._prompt_preview(payload)

        if isinstance(payload, dict) and not is_form:
            out_payload = dict(payload)
            out_payload["model"] = serve_model
            if decision.outcome == "fallback_notice" and requested_model:
                out_payload = _with_fallback_notice(out_payload, requested_model, serve_model)
            body_bytes = json.dumps(out_payload).encode()

        candidates = decision.candidates or [decision.endpoint]

        # Failover: try up to _MAX_ATTEMPTS eligible online endpoints with the
        # same body. A 4xx upstream response is a terminal reply (relayed), not
        # a failover trigger; only 5xx / timeout / transport errors fail over.
        attempts = 0
        for cand in candidates:
            if attempts >= _MAX_ATTEMPTS:
                break
            attempts += 1
            try:
                return await self._forward(request, cand, action, serve_model,
                                           requested_model, body_bytes, note,
                                           prompt=prompt)
            except _UpstreamFailed:
                continue

        # All eligible attempts failed at runtime. If this was the direct-match
        # path (we had candidates for the requested model), apply offline_policy.
        if decision.candidates:
            ep_names = ", ".join(e.name for e in decision.candidates)
            runtime_note = (f"all {len(decision.candidates)} online endpoint(s) for "
                            f"'{requested_model}' failed at runtime ({ep_names})")
            off = self._apply_offline_policy(requested_model or "", runtime_note)
            return await self._run(off, request, action, requested_model,
                                   payload, is_form, stream, body_bytes)
        # Fallback target itself failed (no candidates) — no recursion.
        fail_note = note or "upstream forward failed"
        self._record(requested_model, serve_model, action, "(llmodem)", 502,
                     0.0, fail_note, prompt=prompt)
        return web.json_response({
            "error": {"message": f"llmodem: {fail_note}", "type": "proxy_error",
                      "code": "proxy_error"},
        }, status=502)

    async def _forward(self, request: web.Request, ep: Endpoint, action: str,
                       serve_model: str, requested_model: Optional[str],
                       body_bytes: bytes, note: str,
                       prompt: str = "") -> web.StreamResponse:
        """Forward to a single upstream. Raises `_UpstreamFailed` on 5xx /
        timeout / transport error so the caller can fail over; returns a
        response on any terminal reply (200 or non-5xx)."""
        start = time.time()
        target = _upstream_target(ep, action, request)
        headers = {k: v for k, v in request.headers.items()
                   if k.lower() in ("content-type", "accept", "authorization") or
                   k.lower().startswith("x-")}
        if ep.api_key:
            headers["authorization"] = f"Bearer {ep.api_key}"
        status = 0
        session = self._session
        if session is None:
            raise _UpstreamFailed()  # proxy not started / already stopped
        try:
            async with session.request(
                request.method, target, headers=headers, data=body_bytes
            ) as up:
                status = up.status
                if status >= 500:
                    raw = (await up.read()).decode("utf-8", "replace")
                    self._record(requested_model, serve_model, action, ep.name,
                                 up.status, time.time() - start, note,
                                 prompt=prompt)
                    raise _UpstreamFailed()
                if up.status != 200:
                    raw = (await up.read()).decode("utf-8", "replace")
                    self._record(requested_model, serve_model, action, ep.name,
                                 up.status, time.time() - start, note,
                                 prompt=prompt)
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
                    # Defer committing the response until the first upstream
                    # chunk arrives. If the upstream aborts or produces nothing
                    # before then, nothing has been sent to the client, so the
                    # caller can fail over to the next eligible host instead of
                    # serving a truncated reply.
                    prepared = False
                    parts: list[str] = []
                    usage_detected: dict = {}
                    saw_terminal = False
                    sse_buf = b""
                    try:
                        async for chunk in up.content.iter_any():
                            if not prepared:
                                await resp.prepare(request)
                                prepared = True
                            await resp.write(chunk)
                            sse_buf, term = self._accum_sse(
                                parts, usage_detected, sse_buf, chunk, action)
                            saw_terminal = saw_terminal or term
                    except Exception as e:  # noqa: BLE001
                        if not prepared:
                            # Upstream died before delivering any data. Nothing
                            # committed -> fail over to a healthy host.
                            self._record(requested_model, serve_model, action,
                                         ep.name, 0, time.time() - start,
                                         f"stream error: {e}", prompt=prompt)
                            raise _UpstreamFailed() from e
                        # Already committed to the client: deliver a
                        # well-formed terminated stream instead of a dangling
                        # chunked body (avoids client-side "incomplete chunked
                        # read" / "no finish_reason" drops).
                        await self._finish_stream(resp, serve_model, saw_terminal)
                        self._record(requested_model, serve_model, action, ep.name,
                                     up.status, time.time() - start,
                                     f"stream error: {e}"
                                     + ("" if saw_terminal else "; TRUNCATED"),
                                     prompt=prompt, reply="".join(parts),
                                     usage=usage_detected)
                        return resp
                    if not prepared:
                        # Upstream ended without emitting a single SSE byte
                        # (empty stream, no error surfaced). Fail over.
                        self._record(requested_model, serve_model, action, ep.name,
                                     0, time.time() - start,
                                     "upstream returned empty stream (no SSE data)",
                                     prompt=prompt)
                        raise _UpstreamFailed()
                    await self._finish_stream(resp, serve_model, saw_terminal)
                    trunc_note = note if saw_terminal else (
                        note + "; TRUNCATED: stream ended without finish_reason")
                    self._record(requested_model, serve_model, action, ep.name,
                                 up.status, time.time() - start, trunc_note,
                                 prompt=prompt, reply="".join(parts),
                                 usage=usage_detected)
                    return resp
                raw = await up.read()
                ct = up.headers.get("content-type", "application/json")
                reply, usage = self._extract_reply(action, raw)
                self._record(requested_model, serve_model, action, ep.name,
                             up.status, time.time() - start, note,
                             prompt=prompt, reply=reply, usage=usage)
                return web.Response(status=200, body=raw,
                                    headers={"Content-Type": ct})
        except _UpstreamFailed:
            raise
        except Exception as e:  # noqa: BLE001 — timeout / transport → failover
            self._record(requested_model, serve_model, action, ep.name, 0,
                         time.time() - start, f"forward error: {e}",
                         prompt=prompt)
            raise _UpstreamFailed() from e

    async def _finish_stream(self, resp: web.StreamResponse, serve_model: str,
                             saw_terminal: bool) -> None:
        """Guarantee a well-formed, terminated SSE body to the client.

        If the upstream never emitted a terminal signal ([DONE] or a
        finish_reason chunk), append a synthetic terminal chunk + [DONE] so the
        client does not see a dangling / incomplete chunked response (which the
        OpenAI client would flag as a mid-stream drop). Any write failure here
        is best-effort — the response is already committed.
        """
        if not saw_terminal:
            try:
                term = {
                    "id": "llmodem-stream-truncated",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": serve_model or "",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
                }
                await resp.write(f"data: {json.dumps(term)}\n\n".encode())
                await resp.write(b"data: [DONE]\n\n")
            except Exception:  # noqa: BLE001 - best effort
                pass
        try:
            await resp.write_eof()
        except Exception:  # noqa: BLE001 - best effort
            pass

    def _accum_sse(self, parts: list[str], usage: dict, sse_buf: bytes,
                   chunk: bytes, action: str) -> tuple[bytes, bool]:
        """Accumulate the full reply + usage from an SSE byte stream.

        Returns ``(remaining_buffer, saw_terminal)`` where ``saw_terminal`` is
        True if this chunk contained a terminal signal ([DONE] or a
        finish_reason), so the relay can detect upstream streams that were cut
        short.
        """
        saw_terminal = False
        sse_buf += chunk
        while b"\n\n" in sse_buf:
            ev, sse_buf = sse_buf.split(b"\n\n", 1)
            line = ev.split(b"\n", 1)[0].strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[len(b"data:"):].strip()
            if payload == b"[DONE]":
                saw_terminal = True
                continue
            try:
                obj = json.loads(payload)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                usage.clear()
                usage.update(obj["usage"])
            choices = obj.get("choices") if isinstance(obj, dict) else []
            if not isinstance(choices, list):
                continue
            for ch in choices:
                if not isinstance(ch, dict):
                    continue
                if ch.get("finish_reason") is not None:
                    saw_terminal = True
                if action == "chat/completions":
                    delta = (ch.get("delta") or {}).get("content")
                    if isinstance(delta, str) and delta:
                        parts.append(delta)
                elif action == "completions":
                    text = ch.get("text")
                    if isinstance(text, str) and text:
                        parts.append(text)
        return sse_buf, saw_terminal

    def _record(self, requested: Optional[str], served: str, action: str,
                ep_name: str, status: int, duration: float, note: str,
                prompt: str = "", reply: str = "",
                usage: Optional[dict] = None) -> None:
        usage = usage or {}
        self.stats.record(AccessRecord(
            ts=time.time(), endpoint_name=ep_name, requested_model=requested or "",
            served_model=served, action=action, status=status,
            duration_ms=duration * 1000.0, note=note,
            tokens_in=int(usage.get("prompt_tokens", 0) or 0),
            tokens_out=int(usage.get("completion_tokens", 0) or 0),
            prompt=prompt, reply=reply, usage_raw=usage,
        ))

    def _prompt_preview(self, payload: Optional[dict]) -> str:
        """Full prompt text (all messages/roles) from the request payload."""
        if not isinstance(payload, dict):
            return ""
        msgs = payload.get("messages")
        if isinstance(msgs, list):
            parts = []
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                content = m.get("content")
                if isinstance(content, str) and content:
                    parts.append(f"{m.get('role', '?')}: {content}")
            if parts:
                return "\n".join(parts)
        prompt = payload.get("prompt")
        if isinstance(prompt, str):
            return prompt
        return ""

    def _extract_reply(self, action: str, raw: bytes) -> tuple[str, dict]:
        """Pull a reply + usage from a non-stream upstream JSON body."""
        try:
            obj = json.loads(raw)
        except Exception:  # noqa: BLE001
            return "", {}
        usage = obj.get("usage") if isinstance(obj, dict) else {}
        choices = obj.get("choices") if isinstance(obj, dict) else []
        if not isinstance(choices, list):
            choices = []
        text = ""
        if action == "chat/completions" and choices:
            msg = choices[0].get("message") if isinstance(choices[0], dict) else None
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                text = msg["content"]
        elif action == "completions" and choices:
            txt = choices[0].get("text") if isinstance(choices[0], dict) else None
            if isinstance(txt, str):
                text = txt
        return text, (usage if isinstance(usage, dict) else {})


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
