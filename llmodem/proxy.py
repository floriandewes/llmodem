"""Transparent OpenAI-compatible proxy: routes + falls back + records stats.

Exposes a local OpenAI API (default http://127.0.0.1:8000/v1) that forwards
requests to the highest-priority *online* endpoint that can serve the
requested model. Down endpoints never receive traffic.

The configured default model is reachable under the literal model name
`default`. When the requested model is not available, behaviour is configured
in Settings (`unavailable_model_policy`): either an HTTP 404 `model_not_found`
error, or a fallback onto the default model — and if that is unreachable, the
next reachable model in the user's model order.

Routing is **load-aware** within the eligible set: among online endpoints that
have the requested model we prefer lowest queue, then lowest running, then the
existing priority order. If the chosen online endpoint 5xxs or times out, we
make **one** retry to the next eligible online host with the same body, then
apply `unavailable_model_policy` if that also fails.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import parse_qs, parse_qsl, urlencode

from aiohttp import web, ClientSession, ClientTimeout

from .endpoints import Registry, Endpoint, DEFAULT_MODEL_ALIAS
from .stats import Stats, AccessRecord

log = logging.getLogger("llmodem.proxy")

# Outcomes from _resolve. "ok" / "fallback" forward; the rest short-circuit.
_FORWARD = {"ok", "fallback"}

# Upper bound on forwarding attempts for one request. "One retry, same request
# body, is enough" — so at most the first candidate plus one failover.
_MAX_ATTEMPTS = 2

# Which capability a proxied *service* requires. Actions not listed are text
# services (chat / completions / moderations / passthrough) that must not be
# routed to a model the checker only knows as audio/embedding/image. This is
# what lets whisper speech-to-text be routed to whisper endpoints instead of
# being treated as just another model name.
_SERVICE_CAPABILITY: dict[str, str] = {
    "embeddings": "embedding",
    "images/generations": "image",
    "audio/transcriptions": "audio",
    "audio/speech": "audio",
}
# Capabilities that are *not* plain text generation. A text service must not
# fall back onto one of these; a service-specific one requires its own.
_NON_TEXT_CAPABILITIES = frozenset({"embedding", "image", "audio"})


def _required_capability(action: str) -> Optional[str]:
    return _SERVICE_CAPABILITY.get(action)


def _model_capabilities_allowed(caps: set[str], action: str) -> bool:
    """Whether a model with detected `caps` may serve `action` as a fallback."""
    req = _required_capability(action)
    if req is not None:
        return req in caps
    # Text services accept anything that is not exclusively audio/embedding/
    # image; a vision model still qualifies (it is text-capable too).
    return not (caps & _NON_TEXT_CAPABILITIES)


class _UpstreamFailed(Exception):
    """The upstream attempt failed (5xx, timeout, or transport error).

    Raised by the forwarding path so the handler can fail over to the next
    eligible online endpoint before applying `unavailable_model_policy`. A 4xx
    upstream response is *not* a failure — it is relayed to the client verbatim.
    """


@dataclass
class RouteDecision:
    endpoint: Optional[Endpoint]
    serve_model: str
    note: str
    outcome: str  # ok | fallback | unavailable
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
        self._app = web.Application(client_max_size=registry.max_body_bytes)
        self._runner: Optional[web.AppRunner] = None
        # One aiohttp.ClientSession for the process lifetime, created lazily in
        # start() (needs a running loop) and closed on stop().
        self._session: Optional[ClientSession] = None
        # Serialises heavy audio (whisper) jobs; created lazily on the server
        # loop. Rebuilt by update_limits() when the setting changes.
        self._audio_sem: Optional[asyncio.Semaphore] = None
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

    def update_limits(self) -> None:
        """Apply the Settings -> Audio body-cap / concurrency changes live.

        `web.Application._client_max_size` is read per request, so updating it
        takes effect without restarting the listener. The audio semaphore is
        rebuilt so a new concurrency limit applies on the next audio request.
        """
        self._app._client_max_size = self.registry.max_body_bytes
        self._audio_sem = None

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

    # ---- access-token gate ----
    def _check_token(self, request: web.Request) -> Optional[web.Response]:
        """Enforce the optional proxy access token on /v1 requests.

        Enforcement is governed by the `proxy_token_required` switch: when it
        is off the listener is open (a stored token is ignored); when it is on
        every /v1 request must carry the token as `Authorization: Bearer
        <token>` (or `X-Api-Key`). If the switch is on but no token is set, all
        /v1 requests are refused until one is configured. `/health` is never
        gated so monitoring keeps working.
        """
        if not self.registry.proxy_token_required:
            return None
        token = self.registry.proxy_token
        if token and self._token_ok(request, token):
            return None
        return web.json_response({
            "error": {
                "message": "llmodem: missing or invalid proxy token",
                "type": "invalid_request_error",
                "code": "invalid_api_key",
            },
        }, status=401)

    @staticmethod
    def _token_ok(request: web.Request, token: str) -> bool:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            if auth[7:].strip() == token:
                return True
        return request.headers.get("X-Api-Key", "").strip() == token

    # ---- handlers ----
    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "uptime_s": int(self.stats.uptime)})

    async def _models(self, request: web.Request) -> web.Response:
        err = self._check_token(request)
        if err is not None:
            return err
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
        dm = self.registry.default_model
        if dm:
            if dm not in agg:
                agg[dm] = {"id": dm, "object": "model",
                           "owned_by": "llmodem-default", "endpoints": []}
            # Advertise the alias so clients can discover + request "default".
            agg[DEFAULT_MODEL_ALIAS] = {
                "id": DEFAULT_MODEL_ALIAS, "object": "model",
                "owned_by": f"llmodem -> {dm}", "endpoints": [],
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

    def _pick_fallback_target(self, requested_model: Optional[str], action: str,
                              exclude: Optional[set[str]] = None) -> tuple[Optional[Endpoint], str, str]:
        """Choose an online endpoint + model for fallback. Never a down box.

        Walks the ordered fallback chain (`fallback_model_order`): the default
        model first, then the remaining reachable models in the user's model
        order, serving the first that an online endpoint can carry. Models in
        `exclude` (e.g. already tried and failed this request) are skipped so a
        runtime failure advances down the chain instead of re-picking the same
        model. Models whose detected capabilities do not fit the requested
        service (`action`) are skipped too, so an audio request never falls
        back onto a chat model (or vice versa).
        """
        excl = set(exclude or ())
        reg = self.registry
        for m in reg.fallback_model_order():
            if m in excl:
                continue
            if not _model_capabilities_allowed(reg.model_capabilities(m), action):
                continue
            hosts = reg.find_online_endpoints_with_model(m)
            if hosts:
                note = ""
                if requested_model and requested_model != m:
                    note = f"fallback -> {m}"
                return hosts[0], m, note
        if requested_model:
            return None, requested_model, "no online fallback model"
        return None, "", "no model available"

    def _resolve(self, requested_model: Optional[str], action: str) -> RouteDecision:
        """Pick an online endpoint, or a configured short-circuit outcome."""
        reg = self.registry
        if requested_model == DEFAULT_MODEL_ALIAS:
            # Explicit "default" alias -> the configured default model. If that
            # is not reachable *or does not fit the requested service*, fall
            # through to the unavailable policy.
            eff = reg.default_model
            if eff and _model_capabilities_allowed(
                    reg.model_capabilities(eff), action):
                candidates = self._eligible_online(eff)
                if candidates:
                    return RouteDecision(candidates[0], eff, "", "ok",
                                         candidates=candidates)
            return self._apply_unavailable(requested_model, eff, action)
        if requested_model:
            candidates = self._eligible_online(requested_model)
            if candidates:
                return RouteDecision(candidates[0], requested_model, "", "ok",
                                     candidates=candidates)
            return self._apply_unavailable(requested_model, requested_model, action)
        # Bare request (no model): serve the default model, else the best
        # reachable model that fits the service. Only errors when nothing is
        # reachable.
        ep, serve, note = self._pick_fallback_target(None, action)
        if ep is None:
            return RouteDecision(None, "", note or "no reachable model", "unavailable")
        return RouteDecision(ep, serve, note, "ok")

    def _apply_unavailable(self, requested_model: Optional[str],
                           eff: Optional[str], action: str,
                           runtime_note: Optional[str] = None,
                           exclude: Optional[set[str]] = None) -> RouteDecision:
        """Handle a requested model that is not available, per
        `unavailable_model_policy`.

        `requested_model` is what the client asked for (None for a bare
        request); `eff` is the resolved effective model (used for the
        "default" alias). `runtime_note`, when set, prefixes the message for a
        model whose previously-online host failed mid-flight. `exclude` is the
        set of models already tried and failed this request, skipped so the
        fallback chain advances on runtime failure.
        """
        policy = self.registry.unavailable_model_policy
        label = requested_model or DEFAULT_MODEL_ALIAS
        why = runtime_note or f"model '{label}' not available"
        if policy == "error":
            return RouteDecision(None, eff or requested_model or "", why,
                                 "unavailable")
        ep, serve, note = self._pick_fallback_target(requested_model, action, exclude)
        if ep is None:
            return RouteDecision(None, eff or requested_model or "",
                                 why + "; no reachable fallback model",
                                 "unavailable")
        return RouteDecision(ep, serve, note or f"fallback -> {serve}", "fallback")

    async def _handle(self, request: web.Request, action: str) -> web.StreamResponse:
        err = self._check_token(request)
        if err is not None:
            return err
        requested_model: Optional[str] = None
        body_bytes = await request.read()
        payload: Optional[dict] = None
        # Use the full Content-Type header: aiohttp's `request.content_type`
        # drops parameters, and multipart needs the boundary token.
        ctype = request.headers.get("Content-Type", "") or ""
        is_form = bool(
            "application/x-www-form-urlencoded" in ctype
            or "multipart/form-data" in ctype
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
        elif is_form:
            # Audio transcription posts multipart/form-data; read the `model`
            # field so a whisper request routes to the endpoint that serves
            # that whisper checkpoint instead of the default chat model.
            requested_model = form_field(body_bytes, ctype, "model") or None

        decision = self._resolve(requested_model, action)
        source_ip = self._source_ip(request)
        if action.startswith("audio/"):
            # Heavy whisper jobs are serialised (default 1) so two concurrent
            # uploads don't starve the worker and trip the health probe.
            if self._audio_sem is None:
                self._audio_sem = asyncio.Semaphore(
                    max(1, int(self.registry.max_concurrent_audio)))
            async with self._audio_sem:
                return await self._run(decision, request, action,
                                       requested_model, payload, is_form,
                                       stream, body_bytes, source_ip=source_ip)
        return await self._run(decision, request, action, requested_model,
                               payload, is_form, stream, body_bytes,
                               source_ip=source_ip)

    async def _run(self, decision: RouteDecision, request: web.Request,
                   action: str, requested_model: Optional[str],
                   payload: Optional[dict], is_form: bool, stream: bool,
                   body_bytes: bytes,
                   _exclude: Optional[set[str]] = None,
                   source_ip: str = "") -> web.StreamResponse:
        """Execute a resolved decision: short-circuit or forward (with failover).

        `_exclude` tracks models already attempted-and-failed for this request
        so the fallback chain advances on runtime failure rather than re-trying
        the same model or giving up with a 502 while another model is reachable.
        """
        if decision.outcome not in _FORWARD or decision.endpoint is None:
            status, code, err_type = _error_shape(decision.outcome)
            self._record(requested_model, decision.serve_model, action,
                         decision.endpoint.name if decision.endpoint else "(llmodem)",
                         status, 0.0, decision.note,
                         prompt=self._prompt_preview(payload),
                         source_ip=source_ip)
            return web.json_response({
                "error": {"message": f"llmodem: {decision.note}", "type": err_type,
                          "code": code,
                          "param": "model" if decision.outcome == "unavailable" else None},
            }, status=status)

        serve_model = decision.serve_model or requested_model or ""
        note = decision.note
        prompt = self._prompt_preview(payload)

        if isinstance(payload, dict) and not is_form:
            out_payload = dict(payload)
            out_payload["model"] = serve_model
            body_bytes = json.dumps(out_payload).encode()
        elif (is_form and action.startswith("audio/") and serve_model
              and serve_model != (requested_model or "")):
            # Keep the JSON path's model rewrite promise for the audio service
            # too: a whisper fallback must request the model we actually chose.
            # Only audio forms are touched — an unrelated multipart pass-through
            # must be forwarded byte-for-byte.
            body_bytes = replace_form_field(
                body_bytes, request.headers.get("Content-Type", ""),
                "model", serve_model)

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
                                           prompt=prompt, source_ip=source_ip)
            except _UpstreamFailed:
                continue

        # All eligible attempts failed at runtime. If this was the direct-match
        # path (we had candidates for the requested model), apply
        # `unavailable_model_policy` (fallback chain or a 404 not-found).
        if decision.candidates:
            ep_names = ", ".join(e.name for e in decision.candidates)
            runtime_note = (f"all {len(decision.candidates)} online endpoint(s) for "
                            f"'{requested_model}' failed at runtime ({ep_names})")
            excl = set(_exclude or ())
            if decision.serve_model:
                # Don't re-pick the very model whose endpoints just failed.
                excl.add(decision.serve_model)
            unav = self._apply_unavailable(requested_model, requested_model,
                                           action, runtime_note, excl)
            return await self._run(unav, request, action, requested_model,
                                   payload, is_form, stream, body_bytes,
                                   _exclude=excl, source_ip=source_ip)
        # A fallback-model forward failed at runtime (the direct path had no
        # candidates; this was a fallback). Advance down the model chain —
        # exclude what already failed so we serve the next reachable model
        # instead of a 502, per the user's "next reachable in order, and so on".
        excl = set(_exclude or ())
        failed_model = decision.serve_model
        if failed_model:
            excl.add(failed_model)
        nextep, serve, nnote = self._pick_fallback_target(requested_model, action, excl)
        if nextep is None:
            # Chain exhausted at runtime — a genuine upstream outage.
            fail_note = (note or "upstream forward failed") + \
                        f"; no further reachable model (tried {len(excl)})"
            self._record(requested_model, failed_model or serve_model, action,
                         "(llmodem)", 502, 0.0, fail_note, prompt=prompt,
                         source_ip=source_ip)
            return web.json_response({
                "error": {"message": f"llmodem: {fail_note}",
                          "type": "proxy_error", "code": "proxy_error"},
            }, status=502)
        nxt = RouteDecision(nextep, serve, nnote or f"fallback -> {serve}",
                            "fallback")
        return await self._run(nxt, request, action, requested_model,
                               payload, is_form, stream, body_bytes,
                               _exclude=excl, source_ip=source_ip)

    async def _forward(self, request: web.Request, ep: Endpoint, action: str,
                       serve_model: str, requested_model: Optional[str],
                       body_bytes: bytes, note: str,
                       prompt: str = "", source_ip: str = "") -> web.StreamResponse:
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
                                 prompt=prompt, source_ip=source_ip)
                    raise _UpstreamFailed()
                if up.status != 200:
                    raw = (await up.read()).decode("utf-8", "replace")
                    self._record(requested_model, serve_model, action, ep.name,
                                 up.status, time.time() - start, note,
                                 prompt=prompt, source_ip=source_ip)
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
                                         f"stream error: {e}", prompt=prompt,
                                         source_ip=source_ip)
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
                                     usage=usage_detected, source_ip=source_ip)
                        return resp
                    if not prepared:
                        # Upstream ended without emitting a single SSE byte
                        # (empty stream, no error surfaced). Fail over.
                        self._record(requested_model, serve_model, action, ep.name,
                                     0, time.time() - start,
                                     "upstream returned empty stream (no SSE data)",
                                     prompt=prompt, source_ip=source_ip)
                        raise _UpstreamFailed()
                    await self._finish_stream(resp, serve_model, saw_terminal)
                    trunc_note = note if saw_terminal else (
                        note + "; TRUNCATED: stream ended without finish_reason")
                    self._record(requested_model, serve_model, action, ep.name,
                                 up.status, time.time() - start, trunc_note,
                                 prompt=prompt, reply="".join(parts),
                                 usage=usage_detected, source_ip=source_ip)
                    return resp
                raw = await up.read()
                ct = up.headers.get("content-type", "application/json")
                reply, usage = self._extract_reply(action, raw)
                self._record(requested_model, serve_model, action, ep.name,
                             up.status, time.time() - start, note,
                             prompt=prompt, reply=reply, usage=usage,
                             source_ip=source_ip)
                return web.Response(status=200, body=raw,
                                    headers={"Content-Type": ct})
        except _UpstreamFailed:
            raise
        except Exception as e:  # noqa: BLE001 — timeout / transport → failover
            self._record(requested_model, serve_model, action, ep.name, 0,
                         time.time() - start, f"forward error: {e}",
                         prompt=prompt, source_ip=source_ip)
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

    def _source_ip(self, request: web.Request) -> str:
        """Best-effort client address for the access window.

        Prefers the left-most ``X-Forwarded-For`` value (set when the proxy is
        reached through a reverse proxy), else the direct peer address.
        """
        xff = request.headers.get("X-Forwarded-For")
        if xff:
            first = xff.split(",")[0].strip()
            if first:
                return first
        return str(request.remote or "")

    def _record(self, requested: Optional[str], served: str, action: str,
                ep_name: str, status: int, duration: float, note: str,
                prompt: str = "", reply: str = "",
                usage: Optional[dict] = None,
                source_ip: str = "") -> None:
        usage = usage or {}
        self.stats.record(AccessRecord(
            ts=time.time(), endpoint_name=ep_name, requested_model=requested or "",
            served_model=served, action=action, status=status,
            duration_ms=duration * 1000.0, note=note,
            source_ip=source_ip,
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


# ---- form / multipart helpers -------------------------------------------
# Audio transcription is the one OpenAI service whose request body is a form
# (multipart/form-data). Its `model` field names the whisper checkpoint, so we
# must read (and, on fallback, rewrite) it without disturbing the uploaded
# file. These helpers work on the already-buffered body bytes, so the file is
# forwarded verbatim.
_BOUNDARY_RE = re.compile(r'boundary="?([^";]+)"?', re.I)


def _boundary(content_type: str) -> Optional[str]:
    m = _BOUNDARY_RE.search(content_type or "")
    return m.group(1) if m else None


def _disposition_name(head: bytes) -> Optional[str]:
    m = re.search(rb'name="([^"]*)"', head, re.I)
    return m.group(1).decode("utf-8", "replace") if m else None


def _multipart_parts(body: bytes, boundary: str):
    """Yield `(head_bytes, value_bytes)` for every part of a multipart body."""
    delim = b"--" + boundary.encode("utf-8", "replace")
    for raw in body.split(delim):
        raw = raw.strip(b"\r\n")
        if not raw or raw == b"--":
            continue
        if b"\r\n\r\n" in raw:
            head, value = raw.split(b"\r\n\r\n", 1)
        elif b"\n\n" in raw:
            head, value = raw.split(b"\n\n", 1)
        else:
            head, value = raw, b""
        yield head, value


def form_field(body: bytes, content_type: str, name: str) -> Optional[str]:
    """Return the value of a form field from a urlencoded/multipart body."""
    ct = (content_type or "").lower()
    if "application/x-www-form-urlencoded" in ct:
        values = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
        vals = values.get(name)
        return vals[0] if vals else None
    if "multipart/form-data" in ct:
        boundary = _boundary(content_type)
        if not boundary:
            return None
        for head, value in _multipart_parts(body, boundary):
            if _disposition_name(head) == name:
                return value.decode("utf-8", "replace").strip()
    return None


def replace_form_field(body: bytes, content_type: str, name: str,
                       value: str) -> bytes:
    """Return `body` with form field `name` set to `value`.

    Rewrites (or inserts) the field so a fallback onto a different model is
    actually requested upstream, matching the JSON path's model rewrite. The
    rest of the body — crucially any uploaded audio — is preserved.
    """
    ct = (content_type or "").lower()
    enc = value.encode("utf-8", "replace")
    if "application/x-www-form-urlencoded" in ct:
        pairs = parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)
        out: list[tuple[str, str]] = []
        found = False
        for k, v in pairs:
            if k == name:
                out.append((k, value))
                found = True
            else:
                out.append((k, v))
        if not found:
            out.append((name, value))
        return urlencode(out).encode("utf-8")
    if "multipart/form-data" in ct:
        boundary = _boundary(content_type)
        if not boundary:
            return body
        bnd = re.escape(boundary.encode("utf-8", "replace"))
        # Replace the part whose Content-Disposition names `name`. DOTALL /
        # non-greedy stops at the next boundary, so binary payloads survive.
        pattern = re.compile(
            rb'(name="' + re.escape(name.encode("utf-8", "replace")) +
            rb'".*?\r\n\r\n)(.*?)(\r\n--' + bnd + rb')', re.DOTALL)
        new_body, n = pattern.subn(
            lambda m: m.group(1) + enc + m.group(3), body, count=1)
        if n:
            return new_body
        # Field absent: append a fresh part before the closing boundary so the
        # upstream is told the model we actually chose.
        closing = b"\r\n--" + boundary.encode("utf-8", "replace") + b"--"
        if closing in body:
            part = (b"\r\n--" + boundary.encode("utf-8", "replace") +
                    b'\r\nContent-Disposition: form-data; name="' +
                    name.encode("utf-8", "replace") + b'"\r\n\r\n' + enc)
            return body.replace(closing, part + closing, 1)
        return body
    return body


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
    # A model that is not available is a client-side "not found" regardless of
    # whether it was unadvertised, every host serving it was down, or all the
    # online attempts failed at runtime.
    if outcome == "unavailable":
        return 404, "model_not_found", "invalid_request_error"
    return 503, "no_endpoint", "routing_error"
