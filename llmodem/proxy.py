"""Transparent OpenAI-compatible proxy: routes + falls back + records stats.

Exposes a local OpenAI API (default http://127.0.0.1:8000/v1) that forwards
requests to the highest-priority *online* endpoint that can serve the
requested model. Down endpoints never receive traffic.

The configured default model is reachable under the literal model name
`default`. When the requested model is not available, behaviour is configured
in Settings (`unavailable_model_policy`): either an HTTP 404 `model_not_found`
error, or a fallback onto the default model only. If no default is set, or
the default cannot serve the request, nothing else is substituted.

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
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import parse_qs, parse_qsl, urlencode

from aiohttp import (web, ClientSession, ClientTimeout, ServerTimeoutError)

from . import __version__
from .endpoints import (Registry, Endpoint, DEFAULT_MODEL_ALIAS,
                        MODEL_META_RESERVED_KEYS,
                        DEFAULT_PROXY_SOCK_READ_S, DEFAULT_PROXY_TOTAL_S)
from .park import is_park_endpoint
from .stats import Stats, AccessRecord

log = logging.getLogger("llmodem.proxy")

# Outcomes from _resolve. "ok" / "fallback" forward; the rest short-circuit.
_FORWARD = {"ok", "fallback"}

# Upper bound on forwarding attempts for one request. A silent upstream (no
# bytes within `sock_read`) may be retried on the *same* endpoint once before
# we move on, because a queued request behind a cold prefill is transient while
# a model downgrade is permanent. 5xx / transport failures still advance to the
# next candidate without a same-host retry.
_MAX_ATTEMPTS = 3
_SAME_ENDPOINT_RETRIES = 1
# A parked or loading Spark answers 503. Stay on the requested model.
_PARK_WAIT_S = 600.0

# Actions whose streaming responses are SSE chat/completion chunks. For these
# we commit a liveness preamble immediately, before the upstream has even sent
# headers, so a queued request does not look like a dead proxy.
_SSE_ACTIONS = frozenset({"chat/completions", "completions"})

# SSE comment heartbeat while an admitted upstream is still quiet. The upstream
# itself sends a role preamble quickly; a queued request gets nothing, so this
# is the only client-visible liveness signal until prefill finishes.
_KEEPALIVE_INTERVAL_S = 15.0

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


class _UpstreamBusy(_UpstreamFailed):
    """The Spark serving this model is parked, loading, or holds the park lock.

    The requested model is not replaced. The handler waits and retries the
    same endpoint until it answers or the park wait expires.
    """

    def __init__(self, retry_after: float = 5.0):
        super().__init__()
        self.retry_after = retry_after


def _spark_park_endpoint(ep) -> bool:
    """True for the TensorFold ranks. Other upstreams keep normal failover.

    GLM is 8888, Inkling 8889, DeepSeek 8890, Qwen 8891. A 503 from any of
    these means that model is parked or busy, so the request stays on it.
    """
    url = getattr(ep, "base_url", "") or ""
    return any(port in url for port in (":8888", ":8889", ":8890", ":8891"))


class _UpstreamSilentTimeout(_UpstreamFailed):
    """No upstream bytes arrived within `sock_read`.

    This is the queued-behind-a-long-prefill case. Nothing has been committed
    to the client yet (or only empty synthetic SSE frames), so replaying the
    same request to the same endpoint is safe and preferable to changing model.
    """


@dataclass
class _StreamRelay:
    """State for an SSE response that may be prepared before upstream data."""

    resp: web.StreamResponse
    prepared: bool = False
    synthetic_sent: bool = False
    content_sent: bool = False
    saw_terminal: bool = False
    served_model: str = ""
    parts: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    keepalive: Optional[asyncio.Task] = None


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
        # SSE heartbeat interval; tests may shorten this.
        self._keepalive_interval = _KEEPALIVE_INTERVAL_S
        # The HTTP server runs on its OWN thread + event loop, isolated from the
        # caller's loop (the Textual TUI loop in app.py). See start().
        self._thread: Optional[threading.Thread] = None
        self._srv_loop: Optional[asyncio.AbstractEventLoop] = None
        # Optional thread-safe hook invoked when a Spark park endpoint wakes
        # or reports 503 loading, so sibling park endpoints refresh immediately.
        self.on_park_activity: Optional[Callable[[], None]] = None
        self._setup_routes()

    def _notify_park_activity(self) -> None:
        cb = self.on_park_activity
        if cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001
                log.debug("on_park_activity callback failed", exc_info=True)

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
        Upstream timeouts are applied per request from the live registry, so
        changing them in Settings takes effect immediately too.
        """
        self._app._client_max_size = self.registry.max_body_bytes
        self._audio_sem = None

    def _client_timeout(self) -> ClientTimeout:
        """Upstream timeout policy from the live registry.

        `sock_read` is deliberately generous: a request queued behind a cold
        prompt pass can be byte-silent for minutes. `total` remains a whole-
        request safety cap and is configurable so reasoning streams are not cut
        off close to the client's own patience.
        """
        try:
            sock_read = max(0.1, float(self.registry.proxy_sock_read_s))
        except (TypeError, ValueError):
            sock_read = DEFAULT_PROXY_SOCK_READ_S
        try:
            total = max(sock_read, float(self.registry.proxy_total_s))
        except (TypeError, ValueError):
            total = max(sock_read, DEFAULT_PROXY_TOTAL_S)
        return ClientTimeout(total=total, connect=10, sock_read=sock_read)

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
                    self._session = ClientSession(timeout=self._client_timeout())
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
        return web.json_response({
            "status": "ok",
            "version": __version__,
            "uptime_s": int(self.stats.uptime),
        })

    async def _models(self, request: web.Request) -> web.Response:
        err = self._check_token(request)
        if err is not None:
            return err
        # Accumulate endpoint names per model id (no more last-writer-wins).
        agg: dict[str, dict] = {}
        for ep in self.registry.enabled_ordered():
            for m in ep.models:
                if self.registry.model_disabled(m):
                    continue
                entry = agg.setdefault(m, {
                    "id": m, "object": "model", "owned_by": "", "endpoints": [],
                })
                meta = ep.model_meta.get(m)
                if isinstance(meta, dict):
                    for k, v in meta.items():
                        if k not in MODEL_META_RESERVED_KEYS:
                            entry.setdefault(k, v)
                if ep.name not in entry["endpoints"]:
                    entry["endpoints"].append(ep.name)
        for entry in agg.values():
            entry["owned_by"] = ", ".join(entry["endpoints"]) or "llmodem"
        dm = self.registry.default_model
        if dm and not self.registry.model_disabled(dm):
            if dm not in agg:
                agg[dm] = {"id": dm, "object": "model",
                           "owned_by": "llmodem-default", "endpoints": []}
            # Advertise the alias so clients can discover + request "default".
            default_entry: dict = {
                "id": DEFAULT_MODEL_ALIAS, "object": "model",
                "owned_by": f"llmodem -> {dm}", "endpoints": [],
            }
            for k, v in agg[dm].items():
                if k not in MODEL_META_RESERVED_KEYS:
                    default_entry.setdefault(k, v)
            agg[DEFAULT_MODEL_ALIAS] = default_entry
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
        """Choose the default model for fallback, or none. Never a down box.

        The only substitute is the configured default (`fallback_model_order`).
        There is no chain of other models. The default is skipped when it is
        unset, already excluded (tried and failed this request), or unfit for
        the requested service (`action`), so an audio request never falls back
        onto a chat model (or vice versa). When it does not qualify, the
        requested model is left unchanged.
        """
        excl = set(exclude or ())
        reg = self.registry
        for m in reg.fallback_model_order():
            if m in excl:
                continue
            if not _model_capabilities_allowed(reg.model_capabilities(m), action):
                continue
            hosts = self._eligible_online(m)
            if hosts:
                note = ""
                if requested_model and requested_model != m:
                    note = f"fallback -> {m}"
                return hosts[0], m, note
        if requested_model:
            return None, requested_model, "no default model"
        return None, "", "no default model"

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
        # Bare request (no model): serve the default model when it can carry
        # this service. Do not substitute a different model.
        ep, serve, note = self._pick_fallback_target(None, action)
        if ep is None:
            return RouteDecision(None, "", note or "no default model", "unavailable")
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
        set of models already tried and failed this request. Fallback never
        advances to a different model: the default is the only substitute, and
        a default already in `exclude` means there is nothing left to try.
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
                                 why + "; " + (note or "no default model"),
                                 "unavailable")
        return RouteDecision(ep, serve, note or f"fallback -> {serve}", "fallback")

    async def _handle(self, request: web.Request, action: str) -> web.StreamResponse:
        err = self._check_token(request)
        if err is not None:
            return err
        # The access row exists before the body is read and before any
        # upstream answers, so the stats window can show the live request.
        started = time.time()
        source_ip = self._source_ip(request)
        access = self._open_access(action, source_ip, started)
        try:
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

            prompt = self._prompt_preview(payload)
            self._sync_access(access, requested=requested_model or "",
                              prompt=prompt)
            decision = self._resolve(requested_model, action)
            self._sync_access(
                access,
                requested=requested_model or "",
                served=decision.serve_model or requested_model or "",
                endpoint=decision.endpoint.name if decision.endpoint else "",
                note=decision.note or "",
                prompt=prompt,
            )
            if action.startswith("audio/"):
                # Heavy whisper jobs are serialised (default 1) so two concurrent
                # uploads don't starve the worker and trip the health probe.
                # The access row is already open, including while this waits.
                if self._audio_sem is None:
                    self._audio_sem = asyncio.Semaphore(
                        max(1, int(self.registry.max_concurrent_audio)))
                async with self._audio_sem:
                    return await self._gated_spark(
                        decision, started, request, action, requested_model, access,
                        lambda: self._run(decision, request, action,
                                           requested_model, payload, is_form,
                                           stream, body_bytes, source_ip=source_ip,
                                           access=access, started=started))
            return await self._gated_spark(
                decision, started, request, action, requested_model, access,
                lambda: self._run(decision, request, action, requested_model,
                                   payload, is_form, stream, body_bytes,
                                   source_ip=source_ip, access=access,
                                   started=started))
        finally:
            # Any path that returned without a terminal record (a crash, a
            # client disconnect) still closes the same row instead of leaving
            # it bright forever.
            if not access.done:
                self._record(
                    access.requested_model, access.served_model, action,
                    access.endpoint_name or "(llmodem)",
                    access.status or 0, time.time() - started,
                    access.note or "request ended",
                    prompt=access.prompt, reply=access.reply,
                    usage=access.usage_raw or None, source_ip=source_ip,
                    access=access, final=True)

    async def _run(self, decision: RouteDecision, request: web.Request,
                   action: str, requested_model: Optional[str],
                   payload: Optional[dict], is_form: bool, stream: bool,
                   body_bytes: bytes,
                   _exclude: Optional[set[str]] = None,
                   source_ip: str = "",
                   _relay: Optional[_StreamRelay] = None,
                   access: Optional[AccessRecord] = None,
                   started: float = 0.0) -> web.StreamResponse:
        """Execute a resolved decision: short-circuit or forward (with failover).

        `_exclude` tracks models already attempted-and-failed for this request
        so a failed default is not tried again. A different model is never
        substituted in its place.
        `_relay` carries an already-committed SSE response across retries and
        fallbacks; only empty synthetic frames may have been sent before the
        first real upstream content, so switching hosts remains safe.
        """
        relay = _relay
        # Routing can change the served model (fallback, next host) before the
        # upstream has answered. Rewrite the open row; do not append another.
        prompt = self._prompt_preview(payload)
        ep_name = decision.endpoint.name if decision.endpoint else ""
        self._sync_access(
            access,
            requested=requested_model or "",
            served=decision.serve_model or requested_model or "",
            endpoint=ep_name,
            note=decision.note or "",
            prompt=prompt,
        )
        elapsed = (time.time() - started) if started else 0.0
        if decision.outcome not in _FORWARD or decision.endpoint is None:
            status, code, err_type = _error_shape(decision.outcome)
            note = decision.note
            serve = decision.serve_model or requested_model or ""
            self._record(requested_model, serve, action,
                         decision.endpoint.name if decision.endpoint else "(llmodem)",
                         status, elapsed, note,
                         prompt=prompt,
                         source_ip=source_ip, access=access, final=True)
            if relay is not None:
                await self._ensure_relay_prepared(
                    request, relay, serve, note, requested_model, action)
                await self._finish_relay(relay, serve, False, error={
                    "error": {"message": f"llmodem: {note}",
                              "type": err_type, "code": code,
                              "param": "model" if decision.outcome == "unavailable" else None},
                })
                return relay.resp
            return web.json_response({
                "error": {"message": f"llmodem: {note}", "type": err_type,
                          "code": code,
                          "param": "model" if decision.outcome == "unavailable" else None},
            }, status=status)

        serve_model = decision.serve_model or requested_model or ""
        note = decision.note
        prompt = self._prompt_preview(payload)

        if relay is None and stream and action in _SSE_ACTIONS and not is_form:
            relay = await self._begin_sse(request, action, serve_model,
                                          requested_model, note)
        elif relay is not None and relay.served_model != serve_model:
            if relay.prepared:
                await self._announce_model(relay, serve_model, note,
                                           requested_model, action)
            else:
                await self._ensure_relay_prepared(
                    request, relay, serve_model, note, requested_model, action)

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
        # A byte-silent timeout gets one same-host replay first: it is the
        # queued-behind-a-prefill case, and changing model is a permanent
        # downgrade while a queue wait is transient.
        attempts = 0
        for cand in candidates:
            if attempts >= _MAX_ATTEMPTS:
                break
            same_retries = 0
            while attempts < _MAX_ATTEMPTS:
                attempts += 1
                try:
                    self._sync_access(access, served=serve_model,
                                      endpoint=cand.name, note=note or "")
                    return await self._forward(
                        request, cand, action, serve_model, requested_model,
                        body_bytes, note, prompt=prompt, source_ip=source_ip,
                        stream=stream, relay=relay, access=access,
                        started=started)
                except _UpstreamSilentTimeout:
                    if (same_retries < _SAME_ENDPOINT_RETRIES
                            and (relay is None or not relay.content_sent)):
                        same_retries += 1
                        log.warning(
                            "upstream %s was silent for %ss with nothing sent; "
                            "retrying the same endpoint before changing model",
                            cand.name, self.registry.proxy_sock_read_s)
                        continue
                    if cand.park_state == "loading":
                        cand.park_state = None
                    break
                except _UpstreamBusy as busy:
                    waited = (time.time() - started) if started else 0.0
                    if (relay is not None and relay.content_sent) or waited >= _PARK_WAIT_S:
                        if is_park_endpoint(cand):
                            cand.park_state = "parked"
                        return await self._park_still_busy(
                            request, requested_model, serve_model, action,
                            access, started, relay)
                    delay = min(15.0, max(1.0, float(busy.retry_after)))
                    if waited + delay > _PARK_WAIT_S:
                        delay = max(0.0, _PARK_WAIT_S - waited)
                    log.info(
                        "park wait: %s still busy for %s; retrying the same "
                        "model in %.0fs (%.0fs/%.0fs)",
                        cand.name, serve_model, delay, waited, _PARK_WAIT_S)
                    self._sync_access(
                        access, served=serve_model, endpoint=cand.name,
                        note="waiting; model is loading or parked (%ds)" % int(waited))
                    await asyncio.sleep(delay)
                    attempts -= 1
                    continue
                except _UpstreamFailed:
                    if cand.park_state == "loading":
                        cand.park_state = None
                    break

        # All eligible attempts failed at runtime. If this was the direct-match
        # path (we had candidates for the requested model), apply
        # `unavailable_model_policy` (the default model, or a 404 not-found).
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
                                   _exclude=excl, source_ip=source_ip,
                                   _relay=relay, access=access, started=started)
        # A fallback forward failed at runtime. That forward was the default
        # model. Do not substitute a different model.
        failed_model = decision.serve_model
        fail_note = (note or "upstream forward failed") + \
                    "; not substituting another model"
        fail_elapsed = (time.time() - started) if started else 0.0
        self._record(requested_model, failed_model or serve_model, action,
                     "(llmodem)", 502, fail_elapsed, fail_note, prompt=prompt,
                     source_ip=source_ip, access=access, final=True)
        if relay is not None:
            await self._ensure_relay_prepared(
                request, relay, failed_model or serve_model, fail_note,
                requested_model, action)
            await self._finish_relay(relay, failed_model or serve_model, False,
                                     error={"error": {
                                         "message": f"llmodem: {fail_note}",
                                         "type": "proxy_error",
                                         "code": "proxy_error"}})
            return relay.resp
        return web.json_response({
            "error": {"message": f"llmodem: {fail_note}",
                      "type": "proxy_error", "code": "proxy_error"},
        }, status=502)

    def _llmodem_headers(self, requested_model: Optional[str],
                         serve_model: str, note: str) -> dict[str, str]:
        """Headers that make a downgrade visible to the client.

        The access-log note is not enough: an ordinary-looking 200 with a
        different model in the body is indistinguishable from a correct answer
        for a client that never reads llmodem's log.
        """
        headers = {"X-Llmodem-Served-Model": serve_model or ""}
        downgrade = self._downgrade_note(requested_model, serve_model, note)
        if downgrade:
            headers["X-Llmodem-Fallback"] = downgrade
        return headers

    def _downgrade_note(self, requested_model: Optional[str],
                        serve_model: str, note: str) -> str:
        if not requested_model or not serve_model:
            return ""
        if requested_model == serve_model:
            return ""
        # Requesting the literal `default` alias and getting the configured
        # default model is not a downgrade.
        if (requested_model == DEFAULT_MODEL_ALIAS
                and serve_model == self.registry.default_model):
            return ""
        if note and "fallback" in note:
            return note
        return f"fallback -> {serve_model}"

    async def _write_sse(self, relay: _StreamRelay, data: bytes) -> None:
        async with relay.lock:
            await relay.resp.write(data)

    def _open_chunk(self, action: str, serve_model: str) -> dict:
        created = int(time.time())
        if action == "completions":
            return {
                "id": "llmodem-stream-open",
                "object": "text_completion",
                "created": created,
                "model": serve_model or "",
                "choices": [{"index": 0, "text": "", "finish_reason": None}],
            }
        return {
            "id": "llmodem-stream-open",
            "object": "chat.completion.chunk",
            "created": created,
            "model": serve_model or "",
            "choices": [{"index": 0, "delta": {"role": "assistant"},
                         "finish_reason": None}],
        }

    async def _announce_model(self, relay: _StreamRelay, serve_model: str,
                              note: str, requested_model: Optional[str],
                              action: str) -> None:
        downgrade = self._downgrade_note(requested_model, serve_model, note)
        if downgrade:
            await self._write_sse(relay, f": llmodem: {downgrade}\n\n".encode())
        await self._write_sse(
            relay, f"data: {json.dumps(self._open_chunk(action, serve_model))}\n\n".encode())
        relay.synthetic_sent = True
        relay.served_model = serve_model

    async def _ensure_relay_prepared(self, request: web.Request,
                                     relay: _StreamRelay, serve_model: str,
                                     note: str,
                                     requested_model: Optional[str],
                                     action: str) -> None:
        """Prepare a relay and send its liveness preamble if not already done."""
        if relay.prepared:
            return
        await relay.resp.prepare(request)
        relay.prepared = True
        await self._announce_model(relay, serve_model, note,
                                   requested_model, action)
        self._start_keepalive(relay)

    async def _begin_sse(self, request: web.Request, action: str,
                         serve_model: str, requested_model: Optional[str],
                         note: str) -> _StreamRelay:
        """Commit an SSE response immediately and send a liveness preamble.

        Preparing before upstream headers is what removes the absolute silence
        the client sees while a request is queued behind a cold prefill. Only
        an empty role delta (and optional keepalive comments) is written, so a
        later failover can still switch upstreams at the SSE level.
        """
        headers = self._llmodem_headers(requested_model, serve_model, note)
        headers.update({"content-type": "text/event-stream",
                        "cache-control": "no-cache",
                        "x-accel-buffering": "no"})
        resp = web.StreamResponse(status=200, headers=headers)
        await resp.prepare(request)
        relay = _StreamRelay(resp=resp, prepared=True)
        await self._announce_model(relay, serve_model, note,
                                   requested_model, action)
        self._start_keepalive(relay)
        return relay

    def _start_keepalive(self, relay: _StreamRelay) -> None:
        if relay.keepalive is not None:
            return

        async def _beat() -> None:
            try:
                while True:
                    await asyncio.sleep(self._keepalive_interval)
                    await self._write_sse(relay, b": keepalive\n\n")
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - client may have disconnected
                pass

        relay.keepalive = asyncio.create_task(_beat())

    async def _stop_keepalive(self, relay: _StreamRelay) -> None:
        task = relay.keepalive
        relay.keepalive = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _finish_relay(self, relay: _StreamRelay, serve_model: str,
                            saw_terminal: bool,
                            error: Optional[dict] = None) -> None:
        """Terminate an SSE relay with a valid ending.

        Normal streams get a synthetic terminal chunk + [DONE] if the upstream
        omitted one. A completely failed request gets an OpenAI-shaped error
        event + [DONE] so the client sees the failure instead of a dangling
        chunked body.
        """
        await self._stop_keepalive(relay)
        try:
            if error is not None:
                await self._write_sse(
                    relay, f"data: {json.dumps(error)}\n\n".encode())
                await self._write_sse(relay, b"data: [DONE]\n\n")
            elif not saw_terminal:
                term = {
                    "id": "llmodem-stream-truncated",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": serve_model or "",
                    "choices": [{"index": 0, "delta": {},
                                 "finish_reason": "length"}],
                }
                await self._write_sse(
                    relay, f"data: {json.dumps(term)}\n\n".encode())
                await self._write_sse(relay, b"data: [DONE]\n\n")
            await relay.resp.write_eof()
        except Exception:  # noqa: BLE001 - best effort, response is committed
            pass

    @staticmethod
    def _is_silent_timeout(exc: BaseException) -> bool:
        return isinstance(exc, (asyncio.TimeoutError, ServerTimeoutError))

    def _error_event(self, status: int, raw: str, action: str) -> dict:
        try:
            obj = json.loads(raw)
        except Exception:  # noqa: BLE001
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("error"), dict):
            return obj
        return {"error": {
            "message": raw or f"upstream returned HTTP {status}",
            "type": "proxy_error",
            "code": "upstream_error",
        }}

    async def _gated_spark(self, decision, started, request, action,
                           requested_model, access, runner):
        """One Spark chat at a time so two models do not park each other.

        The waiter holds this HTTP call. It is not sent upstream, and it is
        not given the other model, until the call already on a Spark returns.
        """
        ep = decision.endpoint
        if ep is None or not _spark_park_endpoint(ep):
            return await runner()
        if getattr(self, "_spark_gate", None) is None:
            self._spark_gate = asyncio.Lock()
        waited = (time.time() - started) if started else 0.0
        remain = _PARK_WAIT_S - waited
        if remain <= 0:
            return await self._park_still_busy(
                request, requested_model, decision.serve_model or "",
                action, access, started, None)
        self._sync_access(
            access, served=decision.serve_model or requested_model or "",
            endpoint=ep.name,
            note="waiting for the Spark park lock (%ds)" % int(waited))
        try:
            await asyncio.wait_for(self._spark_gate.acquire(), timeout=remain)
        except asyncio.TimeoutError:
            return await self._park_still_busy(
                request, requested_model, decision.serve_model or "",
                action, access, started, None)
        try:
            return await runner()
        finally:
            self._spark_gate.release()

    async def _park_still_busy(self, request, requested_model, serve_model,
                                action, access, started, relay):
        """The park wait ran out. Say retry, and do not switch model."""
        label = serve_model or requested_model or "the requested model"
        fail_note = "park wait expired; not falling back"
        message = "llmodem: %s is loading or parked; retry the same model" % label
        elapsed = (time.time() - started) if started else 0.0
        self._record(requested_model, serve_model or "", action, "(llmodem)",
                     503, elapsed, fail_note, source_ip=self._source_ip(request),
                     access=access, final=True)
        body = {"error": {"message": message, "type": "proxy_error",
                          "code": "park_busy"}}
        if relay is not None:
            await self._ensure_relay_prepared(
                request, relay, serve_model or "", fail_note,
                requested_model, action)
            await self._finish_relay(relay, serve_model or "", False, error=body)
            return relay.resp
        return web.json_response(body, status=503, headers={"Retry-After": "5"})

    async def _forward(self, request: web.Request, ep: Endpoint, action: str,
                       serve_model: str, requested_model: Optional[str],
                       body_bytes: bytes, note: str,
                       prompt: str = "", source_ip: str = "",
                       stream: bool = False,
                       relay: Optional[_StreamRelay] = None,
                       access: Optional[AccessRecord] = None,
                       started: float = 0.0) -> web.StreamResponse:
        """Forward to a single upstream.

        Raises `_UpstreamSilentTimeout` when nothing meaningful has reached the
        client and the upstream timed out (safe same-host replay), or
        `_UpstreamFailed` for other retryable failures. Returns a response on
        any terminal reply (200 or non-5xx).
        """
        start = time.time()

        def _elapsed() -> float:
            # One row covers the whole request, including earlier attempts.
            return time.time() - (started or start)

        target = _upstream_target(ep, action, request)
        headers = {k: v for k, v in request.headers.items()
                   if k.lower() in ("content-type", "accept", "authorization") or
                   k.lower().startswith("x-")}
        if ep.api_key:
            headers["authorization"] = f"Bearer {ep.api_key}"
        session = self._session
        if session is None:
            raise _UpstreamFailed()  # proxy not started / already stopped
        try:
            async with session.request(
                request.method, target, headers=headers, data=body_bytes,
                timeout=self._client_timeout(),
            ) as up:
                status = up.status
                if status >= 500:
                    raw = (await up.read()).decode("utf-8", "replace")
                    self._record(requested_model, serve_model, action, ep.name,
                                 status, _elapsed(), note,
                                 prompt=prompt, source_ip=source_ip,
                                 access=access, final=False)
                    if status == 503 and _spark_park_endpoint(ep):
                        if ep.park_state != "parking":
                            ep.park_state = "loading"
                        self._notify_park_activity()
                        retry_after = 5.0
                        ra = up.headers.get("Retry-After", "")
                        try:
                            if str(ra).strip():
                                retry_after = float(ra)
                        except (TypeError, ValueError):
                            retry_after = 5.0
                        raise _UpstreamBusy(retry_after)
                    raise _UpstreamFailed()
                if status != 200:
                    raw = (await up.read()).decode("utf-8", "replace")
                    self._record(requested_model, serve_model, action, ep.name,
                                 status, _elapsed(), note,
                                 prompt=prompt, source_ip=source_ip,
                                 access=access, final=True)
                    if relay is not None:
                        await self._ensure_relay_prepared(
                            request, relay, serve_model, note,
                            requested_model, action)
                        await self._finish_relay(
                            relay, serve_model, False,
                            error=self._error_event(status, raw, action))
                        return relay.resp
                    resp_headers = {"Content-Type": "application/json"}
                    resp_headers.update(self._llmodem_headers(
                        requested_model, serve_model, note))
                    return web.Response(status=status, body=raw.encode("utf-8"),
                                        headers=resp_headers)

                if (ep.park_state in ("parked", "loading")
                        or is_park_endpoint(ep)):
                    prev_ps = ep.park_state
                    if ep.park_state != "parking":
                        ep.park_state = "active"
                    if prev_ps != "active":
                        self._notify_park_activity()

                up_sse = (up.headers.get("content-type") or "").startswith(
                    "text/event-stream")
                if up_sse:
                    if relay is None:
                        resp_headers = self._llmodem_headers(
                            requested_model, serve_model, note)
                        resp_headers.update({
                            "content-type": "text/event-stream",
                            "cache-control": "no-cache",
                            "x-accel-buffering": "no",
                        })
                        relay = _StreamRelay(
                            resp=web.StreamResponse(status=200,
                                                    headers=resp_headers),
                            served_model=serve_model)
                    await self._ensure_relay_prepared(
                        request, relay, serve_model, note,
                        requested_model, action)
                    upstream_chunks = 0
                    sse_buf = b""
                    try:
                        async for chunk in up.content.iter_any():
                            upstream_chunks += 1
                            await self._write_sse(relay, chunk)
                            sse_buf, term, content = self._accum_sse(
                                relay.parts, relay.usage, sse_buf, chunk, action)
                            relay.saw_terminal = relay.saw_terminal or term
                            if content:
                                relay.content_sent = True
                                await self._stop_keepalive(relay)
                    except Exception as e:  # noqa: BLE001
                        note_err = f"stream error: {e}"
                        if (not relay.prepared
                                or (not relay.content_sent
                                    and not relay.saw_terminal)):
                            # Nothing meaningful committed -> a same-host retry
                            # or failover is still safe.
                            self._record(requested_model, serve_model, action,
                                         ep.name, 0, _elapsed(),
                                         note_err, prompt=prompt,
                                         source_ip=source_ip,
                                         access=access, final=False)
                            if self._is_silent_timeout(e):
                                raise _UpstreamSilentTimeout() from e
                            raise _UpstreamFailed() from e
                        # Real content is already on the wire: terminate a
                        # well-formed stream instead of dangling the body.
                        await self._finish_relay(
                            relay, serve_model, relay.saw_terminal)
                        self._record(requested_model, serve_model, action, ep.name,
                                     status, _elapsed(),
                                     note_err
                                     + ("" if relay.saw_terminal else "; TRUNCATED"),
                                     prompt=prompt, reply="".join(relay.parts),
                                     usage=relay.usage, source_ip=source_ip,
                                     access=access, final=True, endpoint=ep)
                        return relay.resp
                    if upstream_chunks == 0:
                        # Upstream ended without emitting a single SSE byte
                        # (empty stream, no error surfaced). Fail over.
                        self._record(requested_model, serve_model, action, ep.name,
                                     0, _elapsed(),
                                     "upstream returned empty stream (no SSE data)",
                                     prompt=prompt, source_ip=source_ip,
                                     access=access, final=False)
                        raise _UpstreamFailed()
                    if not relay.content_sent and not relay.saw_terminal:
                        # Only empty deltas / comments arrived, then EOF. Safe
                        # to try another host because no content was committed.
                        self._record(requested_model, serve_model, action, ep.name,
                                     0, _elapsed(),
                                     "upstream ended without content",
                                     prompt=prompt, source_ip=source_ip,
                                     access=access, final=False)
                        raise _UpstreamFailed()
                    await self._finish_relay(
                        relay, serve_model, relay.saw_terminal)
                    trunc_note = note if relay.saw_terminal else (
                        note + "; TRUNCATED: stream ended without finish_reason")
                    self._record(requested_model, serve_model, action, ep.name,
                                 status, _elapsed(), trunc_note,
                                 prompt=prompt, reply="".join(relay.parts),
                                 usage=relay.usage, source_ip=source_ip,
                                 access=access, final=True, endpoint=ep)
                    return relay.resp

                raw = await up.read()
                ct = up.headers.get("content-type", "application/json")
                reply, usage = self._extract_reply(action, raw)
                self._record(requested_model, serve_model, action, ep.name,
                             status, _elapsed(), note,
                             prompt=prompt, reply=reply, usage=usage,
                             source_ip=source_ip, access=access, final=True,
                             endpoint=ep)
                if relay is not None:
                    # The client asked for a stream but the upstream answered
                    # with a non-SSE body. Wrap it in one SSE data event so the
                    # already-committed response is still well formed.
                    await self._ensure_relay_prepared(
                        request, relay, serve_model, note,
                        requested_model, action)
                    try:
                        await self._write_sse(relay, b"data: " + raw + b"\n\n")
                        await self._write_sse(relay, b"data: [DONE]\n\n")
                        relay.content_sent = True
                        relay.saw_terminal = True
                    except Exception:  # noqa: BLE001 - best effort
                        pass
                    await self._finish_relay(relay, serve_model, True)
                    return relay.resp
                resp_headers = {"Content-Type": ct}
                resp_headers.update(self._llmodem_headers(
                    requested_model, serve_model, note))
                return web.Response(status=200, body=raw, headers=resp_headers)
        except _UpstreamFailed:
            raise
        except Exception as e:  # noqa: BLE001 — timeout / transport → failover
            self._record(requested_model, serve_model, action, ep.name, 0,
                         _elapsed(), f"forward error: {e}",
                         prompt=prompt, source_ip=source_ip,
                         access=access, final=False)
            if self._is_silent_timeout(e):
                raise _UpstreamSilentTimeout() from e
            raise _UpstreamFailed() from e

    def _accum_sse(self, parts: list[str], usage: dict, sse_buf: bytes,
                   chunk: bytes, action: str) -> tuple[bytes, bool, bool]:
        """Accumulate reply/usage and detect terminal or real content.

        Returns ``(remaining_buffer, saw_terminal, saw_content)``. `saw_content`
        is True only once a non-empty delta/text has been relayed; until then a
        failover can still switch upstreams without duplicating output.
        """
        saw_terminal = False
        saw_content = False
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
                    delta = ch.get("delta") or {}
                    content = delta.get("content")
                    if isinstance(content, str) and content:
                        parts.append(content)
                        saw_content = True
                    # Tool calls, reasoning content, etc. are meaningful too:
                    # once any non-role delta is non-empty, do not switch host.
                    if isinstance(delta, dict):
                        for key, value in delta.items():
                            if key != "role" and value:
                                saw_content = True
                                break
                elif action == "completions":
                    text = ch.get("text")
                    if isinstance(text, str) and text:
                        parts.append(text)
                        saw_content = True
        return sse_buf, saw_terminal, saw_content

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

    def _open_access(self, action: str, source_ip: str,
                     started: float) -> AccessRecord:
        """Insert the access row at request start, before a reply exists."""
        rec = AccessRecord(
            ts=started, endpoint_name="", requested_model="", served_model="",
            action=action, status=0, duration_ms=0.0, source_ip=source_ip,
            done=False,
        )
        return self.stats.begin(rec)

    def _sync_access(self, access: Optional[AccessRecord], *,
                     requested: str = "", served: str = "",
                     endpoint: str = "", note: str = "",
                     prompt: Optional[str] = None) -> None:
        """Rewrite the open row when the route or model changes."""
        if access is None or access.done:
            return
        fields: dict = {}
        if requested:
            fields["requested_model"] = requested
        if served:
            fields["served_model"] = served
        if endpoint:
            fields["endpoint_name"] = endpoint
        if note:
            fields["note"] = note
        if prompt is not None:
            fields["prompt"] = prompt
        if fields:
            self.stats.update(access.id, **fields)

    def _record(self, requested: Optional[str], served: str, action: str,
                ep_name: str, status: int, duration: float, note: str,
                prompt: str = "", reply: str = "",
                usage: Optional[dict] = None,
                source_ip: str = "",
                access: Optional[AccessRecord] = None,
                final: bool = True,
                endpoint: Optional[Endpoint] = None) -> None:
        """Update the request's single access row.

        `final=False` keeps the row in flight (a failed attempt that will be
        retried). `final=True` grays it out as completed. With no open row,
        a finished record is appended, which is the historical one-shot path.
        """
        usage = usage or {}
        tokens_in = int(usage.get("prompt_tokens", 0) or 0)
        tokens_out = int(usage.get("completion_tokens", 0) or 0)
        fields = dict(
            endpoint_name=ep_name, requested_model=requested or "",
            served_model=served, action=action, status=status,
            duration_ms=duration * 1000.0, note=note,
            source_ip=source_ip,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            prompt=prompt, reply=reply, usage_raw=usage,
        )
        if final and endpoint is not None and tokens_out > 0:
            self.registry.record_proxy_tokens(endpoint.id, served, tokens_out)
        if access is None:
            self.stats.record(AccessRecord(ts=time.time(), **fields))
            return
        if final:
            updated = self.stats.finish(access.id, **fields)
            if updated is None:
                self.stats.record(AccessRecord(ts=access.ts, id=access.id, **fields))
            return
        self.stats.update(access.id, **fields)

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
