"""Proxy routing/rewriting/fallback/failover tests on ephemeral ports.

Each test builds its own mock upstreams on random ports and a fresh temp
config, so the whole module can run in parallel with test_checker / test_app.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from aiohttp import web

from _helpers import make_upstream, serve, free_port

from llmodem.endpoints import Registry, detect_capabilities, SERVICE_CAPABILITIES
from llmodem.stats import AccessRecord, Stats
from llmodem.proxy import Proxy, form_field, replace_form_field


@asynccontextmanager
async def _scenario(tmp_path, endpoints: dict, *,
                    unavailable_model_policy="fallback", default_model=None,
                    max_body_mb=None, body_cap_enabled=None,
                    max_concurrent_audio=None, sock_read_s=None,
                    total_s=None, keepalive_s=None):
    """Serve upstreams, build a registry, mark all online, start a proxy.

    `endpoints` maps name -> dict of make_upstream kwargs (models etc.).
    Optional `service` per endpoint pins its capabilities via
    SERVICE_CAPABILITIES (otherwise the name heuristic is used).
    Yields (client, base_url, registry, registers).
    """
    reg = Registry(path=Path(tmp_path) / "config.json")
    reg.proxy_host = "127.0.0.1"
    reg.proxy_port = free_port()
    reg.unavailable_model_policy = unavailable_model_policy
    reg.default_model = default_model
    if max_body_mb is not None:
        reg.max_body_mb = max_body_mb
    if body_cap_enabled is not None:
        reg.body_cap_enabled = body_cap_enabled
    if max_concurrent_audio is not None:
        reg.max_concurrent_audio = max_concurrent_audio
    if sock_read_s is not None:
        reg.proxy_sock_read_s = sock_read_s
    if total_s is not None:
        reg.proxy_total_s = total_s
    up_ctxs = []
    registers = {}
    try:
        for name, kwargs in endpoints.items():
            model_ids = kwargs.pop("models")
            load = kwargs.pop("load", None)
            service = kwargs.pop("service", "auto")
            app, register = make_upstream(model_ids, id_tag=name, **kwargs)
            cm = serve(app)
            base, runner = await cm.__aenter__()
            up_ctxs.append(cm)
            ep = reg.add(name, base + "/v1")
            registers[name] = register
            ep.online = True
            ep.models = list(model_ids)  # as the checker would discover
            ep.service = service
            caps: dict[str, list[str]] = {}
            if service != "auto":
                # explicit declaration pins every model to that service
                for c in SERVICE_CAPABILITIES.get(service, set()):
                    caps[c] = list(model_ids)
            else:
                for m in model_ids:
                    for c in detect_capabilities(m):
                        caps.setdefault(c, []).append(m)
            ep.capabilities = caps
            if load is not None:
                q, r = load
                ep.metrics = {"metrics": {"queue": float(q), "running": float(r)}, "ok": True}
        proxy = Proxy(reg, Stats(), "127.0.0.1", reg.proxy_port)
        if keepalive_s is not None:
            proxy._keepalive_interval = keepalive_s
        await proxy.start()
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                yield client, f"http://127.0.0.1:{reg.proxy_port}/v1", reg, registers
        finally:
            await proxy.stop()
    finally:
        for cm in reversed(up_ctxs):
            await cm.__aexit__(None, None, None)


def _run(coro):
    return asyncio.run(coro)


def _chat(model, stream=False, messages=None):
    return {"model": model, "messages": messages or [{"role": "user", "content": "hi"}],
            **({"stream": True} if stream else {})}


# ---- basic routing + fallback ---------------------------------------------

def test_routes_to_highest_priority_online(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"]},
            "spark": {"models": ["model-a"]},
        }) as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            j = r.json()
            assert r.status_code == 200
            assert "reply-gold-model-a" in j["choices"][0]["message"]["content"]
            assert regs["spark"]["n"] == 0, "higher-priority endpoint must be chosen"
    _run(go())


def test_unknown_model_error_404(tmp_path):
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}},
                             unavailable_model_policy="error") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            assert r.status_code == 404
            assert r.json()["error"]["code"] == "model_not_found"
    _run(go())


def test_unknown_model_fallback(tmp_path):
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}},
                             default_model="model-a") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            j = r.json()
            assert r.status_code == 200, r.text
            assert "reply-gold-model-a" in j["choices"][0]["message"]["content"]
            assert j["model"] == "model-a"
            # no synthetic notice system message is injected anymore
            assert len(regs["gold"]["last_body"]["messages"]) == 1, \
                regs["gold"]["last_body"]["messages"]
    _run(go())


# ---- load-aware pick ------------------------------------------------------

def test_load_pick_prefers_lowest_queue(tmp_path):
    async def go():
        # gold = priority 0 but load 5; spark = priority 1 but load 1.
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"], "load": (5, 1)},
            "spark": {"models": ["model-a"], "load": (1, 1)},
        }) as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            j = r.json()
            assert r.status_code == 200
            assert "reply-spark-model-a" in j["choices"][0]["message"]["content"]
            assert regs["gold"]["n"] == 0, "lower-queue endpoint must win over priority"
    _run(go())


def test_load_pick_prefers_lowest_running_on_tied_queue(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"], "load": (0, 3)},
            "spark": {"models": ["model-a"], "load": (0, 1)},
        }) as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            j = r.json()
            assert "reply-spark-model-a" in j["choices"][0]["message"]["content"]
            assert regs["gold"]["n"] == 0
    _run(go())


def test_load_pick_falls_back_to_priority_with_no_metrics(tmp_path):
    async def go():
        # no metrics on either host -> load key is +inf for both -> priority wins
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"]},
            "spark": {"models": ["model-a"]},
        }) as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            assert "reply-gold-model-a" in r.json()["choices"][0]["message"]["content"]
            assert regs["spark"]["n"] == 0
    _run(go())


# ---- mid-flight failover --------------------------------------------------

def test_failover_retries_next_eligible_host(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"], "error_status": 500},
            "spark": {"models": ["model-a"]},
        }) as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            j = r.json()
            assert r.status_code == 200, r.text
            assert "reply-spark-model-a" in j["choices"][0]["message"]["content"]
            assert regs["gold"]["n"] >= 1, "first host must be attempted"
            assert regs["spark"]["n"] == 1, "second host must be tried exactly once"
    _run(go())


def test_failover_exhausted_applies_unavailable_error(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"], "error_status": 500},
            "spark": {"models": ["model-a"], "error_status": 500},
        }, unavailable_model_policy="error") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            assert r.status_code == 404
            assert r.json()["error"]["code"] == "model_not_found"
            assert regs["gold"]["n"] == 1 and regs["spark"]["n"] == 1
    _run(go())


def test_failover_exhausted_applies_unavailable_fallback(tmp_path):
    async def go():
        # Both endpoints serving model-a fail at runtime; default model-b is
        # served by a separate healthy online endpoint -> unavailable fallback.
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"], "error_status": 500},
            "spark": {"models": ["model-a"], "error_status": 500},
            "healthy": {"models": ["model-b"]},
        }, default_model="model-b") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            j = r.json()
            assert r.status_code == 200, r.text
            assert j["model"] == "model-b"
            assert "reply-healthy-model-b" in j["choices"][0]["message"]["content"]
            assert regs["gold"]["n"] == 1 and regs["spark"]["n"] == 1
    _run(go())


def test_flaky_default_does_not_advance_to_another_model(tmp_path):
    """A runtime failure of the default model is a 502. The next reachable
    model is not substituted."""
    async def go():
        # Requested model is unknown -> fallback targets default model-b, whose
        # endpoint 5xxs at runtime. model-a is reachable and must stay idle.
        async with _scenario(tmp_path, {
            "err": {"models": ["model-b"], "error_status": 500},
            "good": {"models": ["model-a"]},
        }, default_model="model-b") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            assert r.status_code == 502, r.text
            assert r.json()["error"]["code"] == "proxy_error"
            assert regs["err"]["n"] >= 1, "flaky default must be attempted"
            assert regs["good"]["n"] == 0, "another model must not be substituted"
    _run(go())


def test_flaky_default_502_when_default_fails(tmp_path):
    """When the default model's endpoint fails at runtime, llmodem surfaces a
    502 and does not try the other models."""
    async def go():
        async with _scenario(tmp_path, {
            "errb": {"models": ["model-b"], "error_status": 500},
            "erra": {"models": ["model-a"], "error_status": 500},
        }, default_model="model-b") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            assert r.status_code == 502, r.text
            assert r.json()["error"]["code"] == "proxy_error"
            assert regs["errb"]["n"] >= 1
            assert regs["erra"]["n"] == 0
    _run(go())


# ---- fallback is the default model, or none --------------------------------

def test_no_default_has_no_fallback_candidates(tmp_path):
    """With no default, model order does not become a fallback list."""
    reg = Registry(path=Path(tmp_path) / "c.json")
    gold = reg.add("gold", "http://127.0.0.1:1/v1")
    spark = reg.add("spark", "http://127.0.0.1:2/v1")
    gold.online = True
    gold.models = ["m1"]
    spark.online = True
    spark.models = ["m2"]
    reg.model_order = ["m2", "m1"]
    reg.default_model = None
    assert reg.fallback_model_order() == [], reg.fallback_model_order()


def test_fallback_model_order_is_only_the_online_default(tmp_path):
    """Fallback is the default model when it is online, and nothing else."""
    reg = Registry(path=Path(tmp_path) / "c.json")
    gold = reg.add("gold", "http://127.0.0.1:1/v1")
    spark = reg.add("spark", "http://127.0.0.1:2/v1")
    gold.online = True
    gold.models = ["m1", "m2"]
    spark.online = False
    spark.models = ["m2", "m3"]
    reg.model_order = ["m3", "m1", "m2"]
    reg.default_model = "m2"
    assert reg.fallback_model_order() == ["m2"], reg.fallback_model_order()
    reg.default_model = "m3"  # only on the down host
    assert reg.fallback_model_order() == []
    reg.default_model = None
    assert reg.fallback_model_order() == []


def test_disabled_model_stays_listed_and_is_not_served(tmp_path):
    """Disabling a model hides it from routing without deleting its config."""
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a", "model-b"]},
        }, default_model="model-a",
           unavailable_model_policy="error") as (c, base, reg, regs):
            reg.model_order = ["model-a", "model-b"]
            ep = reg.get_by_name("gold")
            assert ep is not None
            reg.set_model_enabled("model-a", False)
            assert reg.ordered_models() == ["model-a", "model-b"]
            assert ep.models == ["model-a", "model-b"]
            assert reg.default_model == "model-a"
            assert reg.model_order == ["model-a", "model-b"]
            assert reg.fallback_model_order() == []
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            assert r.status_code == 404, r.text
            ids = [d["id"] for d in (await c.get(base + "/models")).json()["data"]]
            assert "model-a" not in ids and "default" not in ids
            assert "model-b" in ids
            r = await c.post(base + "/chat/completions", json=_chat("model-b"))
            assert r.status_code == 200, r.text
            loaded = Registry(path=reg._path)
            assert loaded.disabled_models == ["model-a"]
            assert loaded.default_model == "model-a"
            assert loaded.model_order == ["model-a", "model-b"]
            assert loaded.endpoints[0].name == "gold"
            reg.set_model_enabled("model-a", True)
            assert reg.disabled_models == []
            assert reg.ordered_models() == ["model-a", "model-b"]
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            assert r.status_code == 200, r.text
            ids = [d["id"] for d in (await c.get(base + "/models")).json()["data"]]
            assert "model-a" in ids and "default" in ids
            loaded = Registry(path=reg._path)
            assert loaded.disabled_models == []
            assert loaded.default_model == "model-a"
    _run(go())


def test_unreachable_default_does_not_substitute_another_model(tmp_path):
    """A request for an unknown model does not move to another model when the
    default is down."""
    async def go():
        # default model-x is served only by 'spark', which is DOWN. 'gold'
        # is online and serves model-a + model-b. Neither is a substitute.
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a", "model-b"]},
            "spark": {"models": ["model-x"]},
        }, default_model="model-x") as (c, base, reg, regs):
            for ep in reg.ordered():
                if ep.name == "spark":
                    ep.online = False
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            assert r.status_code == 404, r.text
            assert r.json()["error"]["code"] == "model_not_found"
            assert regs["gold"]["n"] == 0
            assert regs["spark"]["n"] == 0
    _run(go())


def test_no_default_serves_only_the_requested_model(tmp_path):
    """With no default, a named model is served as itself and is not rewritten
    to a different model that happens to be online."""
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"]},
            "spark": {"models": ["model-b"]},
        }, default_model=None) as (c, base, reg, regs):
            assert reg.default_model is None
            assert reg.fallback_model_order() == []
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            assert r.status_code == 404, r.text
            assert r.json()["error"]["code"] == "model_not_found"
            assert regs["gold"]["n"] == 0 and regs["spark"]["n"] == 0
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            j = r.json()
            assert r.status_code == 200, r.text
            assert j["model"] == "model-a"
            assert "reply-gold-model-a" in j["choices"][0]["message"]["content"]
            assert regs["spark"]["n"] == 0
    _run(go())


def test_unavailable_errors_when_nothing_reachable(tmp_path):
    """Fallback enabled but no reachable model at all still yields a routing
    error (does not silently fabricate a model)."""
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"]},
            "spark": {"models": ["model-x"]},
        }, default_model="model-x") as (c, base, reg, regs):
            for ep in reg.ordered():
                ep.online = False
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            assert r.status_code == 404, r.text
            assert r.json()["error"]["code"] == "model_not_found"
    _run(go())


def test_non5xx_upstream_error_is_not_failover(tmp_path):
    async def go():
        # gold returns 400 (a genuine client error) -> relayed, not retried
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"], "error_status": 400},
            "spark": {"models": ["model-a"]},
        }) as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            assert r.status_code == 400
            assert regs["gold"]["n"] == 1
            assert regs["spark"]["n"] == 0, "4xx must not trigger failover"
    _run(go())


# ---- /v1/models aggregation ----------------------------------------------

def test_models_accumulates_endpoints_for_shared_id(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"]},
            "spark": {"models": ["model-a"]},
        }) as (c, base, reg, regs):
            r = await c.get(base + "/models")
            assert r.status_code == 200
            data = r.json()["data"]
            entry = next(d for d in data if d["id"] == "model-a")
            assert sorted(entry["endpoints"]) == ["gold", "spark"], entry
            assert "gold" in entry["owned_by"] and "spark" in entry["owned_by"]
    _run(go())


# ---- streaming relay ------------------------------------------------------

def test_streaming_relay(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"], "stream": True},
        }) as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-a", stream=True))
            assert r.status_code == 200
            body = r.text
            assert "reply-gold-model-a-c0" in body, body
            assert "reply-gold-model-a-c1" in body, body
            assert "data: [DONE]" in body
    _run(go())


def _mk_delayed_stream_upstream(register: dict, *, delay: float = 0.25,
                                content: str = "reply-after-delay"):
    """Upstream that sends SSE headers, then stays quiet before content."""
    app = web.Application()

    async def chat(req: web.Request) -> web.StreamResponse:
        register["n"] += 1
        body = await req.json()
        resp = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await resp.prepare(req)
        await asyncio.sleep(delay)
        chunk = {"id": "x", "object": "chat.completion.chunk",
                 "model": body.get("model"),
                 "choices": [{"index": 0, "delta": {"content": content},
                              "finish_reason": None}]}
        await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
        return resp

    async def models(req: web.Request) -> web.Response:
        return web.json_response({"object": "list",
                                  "data": [{"id": "m-d", "object": "model"}]})

    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_get("/v1/models", models)
    return app


def _mk_slow_first_upstream(register: dict, *, delay: float = 0.6,
                            content: str = "reply-after-retry"):
    """Upstream whose first request holds headers past `sock_read`."""
    app = web.Application()

    async def chat(req: web.Request) -> web.StreamResponse:
        register["n"] += 1
        if register["n"] == 1:
            await asyncio.sleep(delay)
        body = await req.json()
        resp = web.StreamResponse(headers={"content-type": "text/event-stream"})
        try:
            await resp.prepare(req)
            chunk = {"id": "x", "object": "chat.completion.chunk",
                     "model": body.get("model"),
                     "choices": [{"index": 0, "delta": {"content": content},
                                  "finish_reason": None}]}
            await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())
            await resp.write(b"data: [DONE]\n\n")
            await resp.write_eof()
        except Exception:  # noqa: BLE001 - first attempt was cancelled
            pass
        return resp

    async def models(req: web.Request) -> web.Response:
        return web.json_response({"object": "list",
                                  "data": [{"id": "m-slow", "object": "model"}]})

    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_get("/v1/models", models)
    return app


def test_stream_announces_liveness_before_upstream_content(tmp_path):
    """A stream gets a synthetic role delta immediately, before the first real
    upstream content, so the client is not left in absolute silence."""
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"], "stream": True},
        }) as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions",
                             json=_chat("model-a", stream=True))
            assert r.status_code == 200, r.text
            body = r.text
            assert "llmodem-stream-open" in body, body
            assert '"role": "assistant"' in body, body
            assert body.index("llmodem-stream-open") < body.index("reply-gold-model-a-c0")
            assert "data: [DONE]" in body
    _run(go())


def test_stream_keepalive_while_upstream_is_quiet(tmp_path):
    """While an admitted upstream is silent, SSE comments keep the connection
    visibly alive until real content arrives."""
    async def go():
        register = {"n": 0}
        app = _mk_delayed_stream_upstream(register, delay=0.25)
        async with serve(app) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "c.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            reg.proxy_sock_read_s = 5.0
            reg.proxy_total_s = 10.0
            ep = reg.add("slow", base + "/v1")
            ep.online = True
            ep.models = ["m-d"]
            proxy = Proxy(reg, Stats(), "127.0.0.1", reg.proxy_port)
            proxy._keepalive_interval = 0.03
            await proxy.start()
            try:
                async with httpx.AsyncClient(timeout=10.0) as c:
                    r = await c.post(
                        f"http://127.0.0.1:{reg.proxy_port}/v1/chat/completions",
                        json={"model": "m-d", "stream": True,
                              "messages": [{"role": "user", "content": "go"}]})
                assert r.status_code == 200, r.text
                assert ": keepalive" in r.text, r.text
                assert r.text.index("llmodem-stream-open") < r.text.index("reply-after-delay")
                assert "data: [DONE]" in r.text
            finally:
                await proxy.stop()
    _run(go())


def test_silent_timeout_retries_same_endpoint_before_fallback(tmp_path):
    """A byte-silent read timeout (queued behind a cold prefill) is replayed to
    the same endpoint instead of immediately downgrading to another model."""
    async def go():
        register = {"n": 0}
        app = _mk_slow_first_upstream(register, delay=0.6)
        async with serve(app) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "c.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            reg.proxy_sock_read_s = 0.2
            reg.proxy_total_s = 5.0
            ep = reg.add("slow", base + "/v1")
            ep.online = True
            ep.models = ["m-slow"]
            stats = Stats()
            proxy = Proxy(reg, stats, "127.0.0.1", reg.proxy_port)
            await proxy.start()
            try:
                async with httpx.AsyncClient(timeout=10.0) as c:
                    r = await c.post(
                        f"http://127.0.0.1:{reg.proxy_port}/v1/chat/completions",
                        json={"model": "m-slow", "stream": True,
                              "messages": [{"role": "user", "content": "go"}]})
                assert r.status_code == 200, r.text
                assert register["n"] == 2, "first timeout must replay the same endpoint"
                assert "reply-after-retry" in r.text
                assert "data: [DONE]" in r.text
                records = [r for r in stats.recent(10) if r.requested_model == "m-slow"]
                # The timed-out attempt and the replay are one request: the
                # access row is updated in place and ends completed.
                assert len(records) == 1, records
                assert records[0].done is True
                assert records[0].status == 200, records
            finally:
                await proxy.stop()
    _run(go())


def test_access_row_appears_at_start_and_completes_in_place(tmp_path):
    """The access log gains a row when the request starts, not when it ends.

    Holding the upstream open must already show one in-flight row. Releasing
    it updates that same row to completed instead of appending a second one.
    """
    async def go():
        gate = asyncio.Event()
        seen = {}
        holder = {}

        app = web.Application()

        async def chat(req: web.Request) -> web.Response:
            rows = holder["stats"].recent(10)
            seen["during"] = [
                (r.id, r.done, r.requested_model, r.served_model, r.status)
                for r in rows]
            await gate.wait()
            return web.json_response({
                "id": "x", "object": "chat.completion", "model": "m-live",
                "choices": [{"index": 0, "message": {
                    "role": "assistant", "content": "done-reply"},
                    "finish_reason": "stop"}],
            })

        async def models(_req: web.Request) -> web.Response:
            return web.json_response(
                {"object": "list", "data": [{"id": "m-live", "object": "model"}]})

        app.router.add_post("/v1/chat/completions", chat)
        app.router.add_get("/v1/models", models)

        async with serve(app) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "c.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            ep = reg.add("box", base + "/v1")
            ep.online = True
            ep.models = ["m-live"]
            stats = Stats()
            holder["stats"] = stats
            proxy = Proxy(reg, stats, "127.0.0.1", reg.proxy_port)
            await proxy.start()
            task = None
            try:
                async with httpx.AsyncClient(timeout=10.0) as c:
                    task = asyncio.create_task(c.post(
                        f"http://127.0.0.1:{reg.proxy_port}/v1/chat/completions",
                        json={"model": "m-live",
                              "messages": [{"role": "user", "content": "go"}]}))
                    for _ in range(50):
                        if seen.get("during"):
                            break
                        await asyncio.sleep(0.05)
                    assert seen.get("during"), "request never reached the upstream"
                    assert len(seen["during"]) == 1, seen["during"]
                    rid, done, requested, served, status = seen["during"][0]
                    assert done is False
                    assert requested == "m-live"
                    assert served == "m-live"
                    assert status == 0
                    live = stats.recent(10)
                    assert len(live) == 1 and live[0].id == rid
                    assert live[0].done is False
                    # The daemon snapshot must keep the in-flight flag.
                    again = live[0].to_dict()
                    assert again["done"] is False
                    assert AccessRecord.from_dict(again).done is False
                    gate.set()
                    r = await task
                assert r.status_code == 200, r.text
                rows = stats.recent(10)
                assert len(rows) == 1, rows
                rec = rows[0]
                assert rec.id == rid
                assert rec.done is True
                assert rec.status == 200
                assert "done-reply" in rec.reply
                assert stats.all_stats()[0].requests == 1
            finally:
                gate.set()
                if task is not None and not task.done():
                    try:
                        await task
                    except Exception:  # noqa: BLE001 - cleanup only
                        pass
                await proxy.stop()
    _run(go())


def test_model_change_rewrites_the_same_access_row(tmp_path):
    """A fallback to another model updates the open row. It does not add one."""
    async def go():
        snaps = []
        holder = {}

        def snapshot(tag: str) -> None:
            rows = holder["stats"].recent(10)
            snaps.append((tag, [
                (r.id, r.done, r.requested_model, r.served_model) for r in rows]))

        def chat_app(tag: str, *, fail: bool) -> web.Application:
            app = web.Application()

            async def chat(req: web.Request) -> web.Response:
                snapshot(tag)
                if fail:
                    return web.json_response(
                        {"error": {"message": "upstream exploded"}}, status=500)
                return web.json_response({
                    "id": "x", "object": "chat.completion", "model": "model-b",
                    "choices": [{"index": 0, "message": {
                        "role": "assistant", "content": "reply-fallback"},
                        "finish_reason": "stop"}],
                })

            async def models(_req: web.Request) -> web.Response:
                mid = "model-a" if fail else "model-b"
                return web.json_response(
                    {"object": "list", "data": [{"id": mid, "object": "model"}]})

            app.router.add_post("/v1/chat/completions", chat)
            app.router.add_get("/v1/models", models)
            return app

        gold = serve(chat_app("gold", fail=True))
        good = serve(chat_app("good", fail=False))
        async with gold as (gold_base, _g), good as (good_base, _b):
            reg = Registry(path=Path(tmp_path) / "c.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            reg.unavailable_model_policy = "fallback"
            reg.default_model = "model-b"
            ep_a = reg.add("gold", gold_base + "/v1")
            ep_a.online = True
            ep_a.models = ["model-a"]
            ep_b = reg.add("good", good_base + "/v1")
            ep_b.online = True
            ep_b.models = ["model-b"]
            stats = Stats()
            holder["stats"] = stats
            proxy = Proxy(reg, stats, "127.0.0.1", reg.proxy_port)
            await proxy.start()
            try:
                async with httpx.AsyncClient(timeout=10.0) as c:
                    r = await c.post(
                        f"http://127.0.0.1:{reg.proxy_port}/v1/chat/completions",
                        json={"model": "model-a",
                              "messages": [{"role": "user", "content": "go"}]})
                assert r.status_code == 200, r.text
                assert "reply-fallback" in r.text
                assert [s[0] for s in snaps] == ["gold", "good"], snaps
                gold_rows = snaps[0][1]
                good_rows = snaps[1][1]
                assert len(gold_rows) == 1, gold_rows
                assert gold_rows[0][1] is False
                assert gold_rows[0][2] == "model-a"
                assert gold_rows[0][3] == "model-a"
                assert len(good_rows) == 1, good_rows
                assert good_rows[0][0] == gold_rows[0][0]
                assert good_rows[0][1] is False
                assert good_rows[0][2] == "model-a"
                assert good_rows[0][3] == "model-b", good_rows
                rows = stats.recent(10)
                assert len(rows) == 1, rows
                rec = rows[0]
                assert rec.id == gold_rows[0][0]
                assert rec.done is True
                assert rec.status == 200
                assert rec.requested_model == "model-a"
                assert rec.served_model == "model-b"
                assert stats.all_stats()
                assert sum(s.requests for s in stats.all_stats()) == 1
            finally:
                await proxy.stop()
    _run(go())


def test_stream_downgrade_is_visible_to_client(tmp_path):
    """A fallback is announced in the SSE stream and response headers, not just
    the access log the client never reads."""
    async def go():
        async with _scenario(tmp_path, {
            "good": {"models": ["model-b"]},
        }, default_model="model-b") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions",
                             json=_chat("model-zzz", stream=True))
            assert r.status_code == 200, r.text
            assert ": llmodem: fallback -> model-b" in r.text, r.text
            assert "reply-good-model-b" in r.text
            assert "data: [DONE]" in r.text
            assert r.headers.get("x-llmodem-served-model") == "model-b"
            assert r.headers.get("x-llmodem-fallback") == "fallback -> model-b"
    _run(go())


def test_runtime_stream_fallback_is_announced_mid_stream(tmp_path):
    """When the requested model's endpoint fails after the stream is committed,
    the switch to a fallback model is announced before its first content."""
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"], "error_status": 500},
            "good": {"models": ["model-b"], "stream": True},
        }, default_model="model-b") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions",
                             json=_chat("model-a", stream=True))
            assert r.status_code == 200, r.text
            assert ": llmodem: fallback -> model-b" in r.text, r.text
            assert "reply-good-model-b-c0" in r.text
            assert "data: [DONE]" in r.text
            assert regs["gold"]["n"] == 1
            assert regs["good"]["n"] == 1
    _run(go())


def test_nonstream_downgrade_headers_are_visible(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"]},
        }, default_model="model-a") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            assert r.status_code == 200, r.text
            assert r.headers.get("x-llmodem-served-model") == "model-a"
            assert r.headers.get("x-llmodem-fallback") == "fallback -> model-a"
    _run(go())


# ---- prompt / answer capture (for the ACCESS-window inspect) ---------------

def test_captures_prompt_and_reply(tmp_path):
    """A proxied chat request lands in the access log with the prompt, the
    answer and (when the upstream reports it) token usage."""
    async def go():
        upstream, _reg = make_upstream(["mod-xl"], id_tag="box")
        async with serve(upstream) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "c.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            ep = reg.add("box", base + "/v1")
            ep.online = True
            ep.models = ["mod-xl"]
            stats = Stats()
            proxy = Proxy(reg, stats, "127.0.0.1", reg.proxy_port)
            await proxy.start()
            try:
                async with httpx.AsyncClient(timeout=10.0) as c:
                    r = await c.post(
                        f"http://127.0.0.1:{reg.proxy_port}/v1/chat/completions",
                        json={"model": "mod-xl",
                              "messages": [{"role": "user",
                                            "content": "hello inspect me"}]})
                assert r.status_code == 200
                rec = stats.recent(10)[-1]
                assert "user: hello inspect me" in rec.prompt, rec.prompt
                assert "reply-box-mod-xl" in rec.reply, rec.reply
                assert rec.action == "chat/completions"
                assert rec.served_model == "mod-xl"
            finally:
                await proxy.stop()
    _run(go())


def test_captures_full_prompt_not_truncated(tmp_path):
    """Inspect content is stored in FULL — a long prompt/answer is not cut to a
    head (regression: previews used to be truncated at 1000 chars)."""
    async def go():
        long_content = "S" * 5000
        upstream, _reg = make_upstream(["mod-xl"], id_tag="box")
        async with serve(upstream) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "c.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            ep = reg.add("box", base + "/v1")
            ep.online = True
            ep.models = ["mod-xl"]
            stats = Stats()
            proxy = Proxy(reg, stats, "127.0.0.1", reg.proxy_port)
            await proxy.start()
            try:
                async with httpx.AsyncClient(timeout=10.0) as c:
                    r = await c.post(
                        f"http://127.0.0.1:{reg.proxy_port}/v1/chat/completions",
                        json={"model": "mod-xl",
                              "messages": [{"role": "user", "content": long_content}]})
                assert r.status_code == 200
                rec = stats.recent(10)[-1]
                assert long_content in rec.prompt, "prompt must not be truncated"
                assert rec.prompt.endswith(long_content)
                assert "reply-box-mod-xl" in rec.reply
            finally:
                await proxy.stop()
    _run(go())


def test_captures_reply_from_stream(tmp_path):
    """SSE streams also accumulate the assistant reply into the access log."""
    async def go():
        upstream, _reg = make_upstream(["mod-xl"], id_tag="box", stream=True)
        async with serve(upstream) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "c.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            ep = reg.add("box", base + "/v1")
            ep.online = True
            ep.models = ["mod-xl"]
            stats = Stats()
            proxy = Proxy(reg, stats, "127.0.0.1", reg.proxy_port)
            await proxy.start()
            try:
                async with httpx.AsyncClient(timeout=10.0) as c:
                    r = await c.post(
                        f"http://127.0.0.1:{reg.proxy_port}/v1/chat/completions",
                        json={"model": "mod-xl", "stream": True,
                              "messages": [{"role": "user", "content": "go"}]})
                assert r.status_code == 200
                rec = stats.recent(10)[-1]
                assert "reply-box-mod-xl-c0" in rec.reply, rec.reply
                assert "reply-box-mod-xl-c1" in rec.reply, rec.reply
            finally:
                await proxy.stop()
    _run(go())


# ---- misc -----------------------------------------------------------------

def test_health(tmp_path):
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}}) as (c, base, reg, regs):
            h = (await c.get("http://127.0.0.1:%d/health" % reg.proxy_port)).json()
            assert h["status"] == "ok"
    _run(go())


def test_no_online_endpoint_unavailable_error(tmp_path):
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}},
                             unavailable_model_policy="error") as (c, base, reg, regs):
            for ep in reg.ordered():
                ep.online = False
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            assert r.status_code == 404
            assert r.json()["error"]["code"] == "model_not_found"
    _run(go())


# ---- "default" model alias -------------------------------------------------

def test_default_alias_routes_to_default_model(tmp_path):
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}},
                             default_model="model-a") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("default"))
            j = r.json()
            assert r.status_code == 200, r.text
            assert j["model"] == "model-a", j
            assert "reply-gold-model-a" in j["choices"][0]["message"]["content"]
    _run(go())


def test_default_alias_appears_in_models_listing(tmp_path):
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}},
                             default_model="model-a") as (c, base, reg, regs):
            r = await c.get(base + "/models")
            assert r.status_code == 200
            ids = [d["id"] for d in r.json()["data"]]
            assert "default" in ids, ids
    _run(go())


def test_default_alias_no_default_configured_errors(tmp_path):
    async def go():
        # no default_model set -> "default" is not available -> 404 under error
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}},
                             unavailable_model_policy="error") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("default"))
            assert r.status_code == 404, r.text
            assert r.json()["error"]["code"] == "model_not_found"
    _run(go())


def test_default_alias_does_not_substitute_when_default_down(tmp_path):
    async def go():
        # default model-x served only by DOWN 'spark'; 'gold' online serves
        # model-a. Requesting the literal "default" must not become model-a.
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"]},
            "spark": {"models": ["model-x"]},
        }, default_model="model-x") as (c, base, reg, regs):
            for ep in reg.ordered():
                if ep.name == "spark":
                    ep.online = False
            r = await c.post(base + "/chat/completions", json=_chat("default"))
            assert r.status_code == 404, r.text
            assert r.json()["error"]["code"] == "model_not_found"
            assert regs["gold"]["n"] == 0
            assert regs["spark"]["n"] == 0
    _run(go())


# ---- upstream stream-drop resilience ---------------------------------------
# Regression: a stream that the upstream cuts short (no [DONE]/finish_reason)
# must (a) never be served as a dangling chunked body and (b) be recorded as
# TRUNCATED; and a stream that aborts before delivering any data must fail over
# to the next eligible healthy host instead of serving a truncated reply.

def _mk_bad_stream_upstream(register: dict, mode: str):
    """Mock upstream that misbehaves inside an SSE stream.

    mode=\"empty\": writes nothing and ends (no data, no [DONE]).
    mode=\"trunc\": writes one content chunk, then ends WITHOUT [DONE].
    Returns (aiohttp app).
    """
    app = web.Application()

    async def chat(req: web.Request) -> web.StreamResponse:
        register["n"] += 1
        body = await req.json()
        resp = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await resp.prepare(req)
        if mode == "trunc":
            chunk = {"id": "x", "object": "chat.completion.chunk",
                     "model": body.get("model"),
                     "choices": [{"index": 0, "delta": {"content": "PARTIAL"},
                                  "finish_reason": None}]}
            await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await resp.write_eof()
        return resp

    async def models(req: web.Request) -> web.Response:
        return web.json_response({"object": "list", "data": [{"id": "m-d", "object": "model"}]})

    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_get("/v1/models", models)
    return app


def _start(target: Registry) -> "tuple[Proxy, Stats]":
    stats = Stats()
    return Proxy(target, stats, "127.0.0.1", target.proxy_port), stats


def test_truncated_stream_terminates_and_records_truncated(tmp_path):
    """A stream cut short (partial text, no [DONE]) is delivered as a
    well-formed SSE body with a synthetic terminal + [DONE], and logged with a
    TRUNCATED note so the operator can see the upstream misbehaved."""
    async def go():
        bad_reg = {"n": 0}
        bad_app = _mk_bad_stream_upstream(bad_reg, "trunc")
        async with serve(bad_app) as (bb, _r):
            reg = Registry(path=Path(tmp_path) / "c.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            ep = reg.add("bad", bb + "/v1")
            ep.online = True
            ep.models = ["m-d"]
            proxy, stats = _start(reg)
            await proxy.start()
            try:
                async with httpx.AsyncClient(timeout=10.0) as c:
                    r = await c.post(
                        f"http://127.0.0.1:{reg.proxy_port}/v1/chat/completions",
                        json={"model": "m-d", "stream": True,
                              "messages": [{"role": "user", "content": "go"}]})
                assert r.status_code == 200, r.text
                assert "PARTIAL" in r.text
                assert "data: [DONE]" in r.text, "truncated stream must be terminated"
                rec = stats.recent(10)[-1]
                assert "TRUNCATED" in rec.note, rec.note
            finally:
                await proxy.stop()
    _run(go())


def test_empty_stream_fails_over_to_healthy_host(tmp_path):
    """An upstream that aborts before delivering any SSE data must NOT be
    served as an empty 200 — it must fail over to the next healthy host."""
    async def go():
        bad_reg = {"n": 0}
        good_reg = {"n": 0}
        bad_app = _mk_bad_stream_upstream(bad_reg, "empty")
        good_app, _g = make_upstream(["m-d"], id_tag="good", stream=True,
                                     chat_calls=good_reg)
        async with serve(bad_app) as (bb, _r1):
            async with serve(good_app) as (gb, _r2):
                reg = Registry(path=Path(tmp_path) / "c.json")
                reg.proxy_host = "127.0.0.1"
                reg.proxy_port = free_port()
                bad = reg.add("bad", bb + "/v1")
                bad.online = True
                bad.models = ["m-d"]
                good = reg.add("good", gb + "/v1")
                good.online = True
                good.models = ["m-d"]
                proxy, _stats = _start(reg)
                await proxy.start()
                try:
                    async with httpx.AsyncClient(timeout=10.0) as c:
                        r = await c.post(
                            f"http://127.0.0.1:{reg.proxy_port}/v1/chat/completions",
                            json={"model": "m-d", "stream": True,
                                  "messages": [{"role": "user", "content": "go"}]})
                    assert r.status_code == 200, r.text
                    assert "reply-good-m-d-c0" in r.text
                    assert "data: [DONE]" in r.text
                    assert bad_reg["n"] == 1, "bad host attempted first"
                    assert good_reg["n"] == 1, "failover reached healthy host"
                finally:
                    await proxy.stop()
    _run(go())


# ---- proxy access token ---------------------------------------------------

def test_open_listener_when_no_token(tmp_path):
    """With no token configured the listener stays open (unchanged default)."""
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}}) as (c, base, reg, regs):
            assert reg.proxy_token == ""
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            assert r.status_code == 200, r.text
    _run(go())


def test_token_not_required_keeps_listener_open(tmp_path):
    """A stored token with the require-switch OFF must NOT be enforced, so the
    listener stays open (the token can be saved for later use)."""
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}}) as (c, base, reg, regs):
            reg.proxy_token = "s3cret"
            reg.proxy_token_required = False
            # no token presented, yet the request is served
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            assert r.status_code == 200, r.text
            r = await c.get(base + "/models")
            assert r.status_code == 200, r.text
    _run(go())


def test_token_required_without_token_rejects_all(tmp_path):
    """Requiring a token while none is configured must fail closed."""
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}}) as (c, base, reg, regs):
            reg.proxy_token_required = True
            reg.proxy_token = ""
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            assert r.status_code == 401, r.text
            assert r.json()["error"]["code"] == "invalid_api_key"
    _run(go())


def test_token_required_for_v1_requests(tmp_path):
    """With the switch ON and a token set, /v1 must reject requests lacking/with
    a wrong token and accept the right one (Authorization: Bearer, X-Api-Key)."""
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}}) as (c, base, reg, regs):
            reg.proxy_token = "s3cret"
            reg.proxy_token_required = True
            # no token -> 401
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            assert r.status_code == 401, r.text
            assert r.json()["error"]["code"] == "invalid_api_key"
            # wrong token -> 401
            r = await c.post(base + "/chat/completions", json=_chat("model-a"),
                             headers={"Authorization": "Bearer nope"})
            assert r.status_code == 401, r.text
            # correct Bearer -> forwarded
            r = await c.post(base + "/chat/completions", json=_chat("model-a"),
                             headers={"Authorization": "Bearer s3cret"})
            assert r.status_code == 200, r.text
            assert "reply-gold-model-a" in r.json()["choices"][0]["message"]["content"]
            # correct X-Api-Key -> forwarded too
            r = await c.post(base + "/chat/completions", json=_chat("model-a"),
                             headers={"X-Api-Key": "s3cret"})
            assert r.status_code == 200, r.text
    _run(go())


def test_token_required_for_models_listing(tmp_path):
    """Connecting to the proxy (/v1/models) also requires the token."""
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}}) as (c, base, reg, regs):
            reg.proxy_token = "tok"
            reg.proxy_token_required = True
            r = await c.get(base + "/models")
            assert r.status_code == 401, r.text
            r = await c.get(base + "/models", headers={"Authorization": "Bearer tok"})
            assert r.status_code == 200, r.text
    _run(go())


def test_health_is_never_gated_by_token(tmp_path):
    """Monitoring /health must stay reachable even when a token is set."""
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}}) as (c, base, reg, regs):
            reg.proxy_token = "tok"
            reg.proxy_token_required = True
            h = (await c.get("http://127.0.0.1:%d/health" % reg.proxy_port)).json()
            assert h["status"] == "ok"
    _run(go())


def test_token_and_switch_persisted_in_config(tmp_path):
    reg = Registry(path=Path(tmp_path) / "c.json")
    reg.proxy_token = "persist-me"
    reg.proxy_token_required = True
    reg.save()
    reloaded = Registry(path=Path(tmp_path) / "c.json")
    assert reloaded.proxy_token == "persist-me"
    assert reloaded.proxy_token_required is True


def test_legacy_config_with_token_defaults_to_required(tmp_path):
    """An old config that has a token but no switch must keep enforcing it
    (backwards compatible)."""
    cfg = Path(tmp_path) / "c.json"
    cfg.write_text(json.dumps({"proxy": {"host": "1.2.3.4", "port": 8000,
                                          "token": "old"}}))
    reg = Registry(path=cfg)
    assert reg.proxy_token == "old"
    assert reg.proxy_token_required is True


def test_config_without_token_defaults_to_open(tmp_path):
    cfg = Path(tmp_path) / "c.json"
    cfg.write_text(json.dumps({"proxy": {"host": "1.2.3.4", "port": 8000}}))
    reg = Registry(path=cfg)
    assert reg.proxy_token == ""
    assert reg.proxy_token_required is False


# ---- whisper speech-to-text (audio transcription) --------------------------
# Audio transcription is the one OpenAI service whose body is multipart/form,
# naming the whisper checkpoint in a `model` field. These tests lock in that a
# whisper request routes to the whisper endpoint, never to the default chat
# model, and that service capability is respected in both directions.

def _transcribe_kwargs(model=None):
    """httpx kwargs for a multipart transcription request (with optional model)."""
    kw = {"files": {"file": ("clip.mp3", b"RIFFxxxx", "audio/mpeg")}}
    if model is not None:
        kw["data"] = {"model": model}
    return kw


def test_audio_transcription_routes_by_multipart_model(tmp_path):
    """A multipart transcription naming a whisper model goes to the endpoint
    serving that model, even when a chat endpoint is present and online."""
    async def go():
        async with _scenario(tmp_path, {
            "whisper": {"models": ["whisper-1"], "transcribe": True},
            "chat": {"models": ["chat-model"]},
        }, default_model="chat-model") as (c, base, reg, regs):
            r = await c.post(base + "/audio/transcriptions",
                             **_transcribe_kwargs("whisper-1"))
            assert r.status_code == 200, r.text
            assert r.json()["text"] == "transcript-whisper-whisper-1"
            assert regs["whisper"]["last_form"]["model"] == "whisper-1"
            assert regs["chat"]["n"] == 0, "audio must not hit the chat endpoint"
    _run(go())


def test_audio_without_model_uses_default_only_when_it_fits(tmp_path):
    """A transcription that omits `model` is served by the default only when
    that default can do audio. It is not rewritten onto a different model."""
    async def go():
        async with _scenario(tmp_path, {
            "whisper": {"models": ["whisper-1"], "transcribe": True},
            "chat": {"models": ["chat-model"]},
        }, default_model="chat-model") as (c, base, reg, regs):
            r = await c.post(base + "/audio/transcriptions",
                             **_transcribe_kwargs())
            assert r.status_code == 404, r.text
            assert r.json()["error"]["code"] == "model_not_found"
            assert regs["whisper"]["n"] == 0
            assert regs["chat"]["n"] == 0
        (Path(tmp_path) / "config.json").unlink(missing_ok=True)
        async with _scenario(tmp_path, {
            "whisper": {"models": ["whisper-1"], "transcribe": True},
            "chat": {"models": ["chat-model"]},
        }, default_model="whisper-1") as (c, base, reg, regs):
            r = await c.post(base + "/audio/transcriptions",
                             **_transcribe_kwargs())
            assert r.status_code == 200, r.text
            assert r.json()["text"] == "transcript-whisper-whisper-1"
            assert regs["whisper"]["last_form"]["model"] == "whisper-1"
            assert regs["chat"]["n"] == 0
    _run(go())


def test_audio_request_does_not_fall_back_to_chat_model(tmp_path):
    """A transcription for an unavailable whisper model must NOT be replayed
    against a text model under the fallback policy — that would 404 upstream.
    It surfaces a model_not_found instead."""
    async def go():
        async with _scenario(tmp_path, {
            "chat": {"models": ["chat-model"]},
        }, default_model="chat-model", unavailable_model_policy="fallback") as (c, base, reg, regs):
            r = await c.post(base + "/audio/transcriptions",
                             **_transcribe_kwargs("whisper-missing"))
            assert r.status_code == 404, r.text
            assert r.json()["error"]["code"] == "model_not_found"
            assert regs["chat"]["n"] == 0
    _run(go())


def test_chat_request_does_not_fall_back_to_another_model(tmp_path):
    """With no default, an unknown chat model is not rewritten onto whisper
    or onto another chat model, whatever the model order says."""
    async def go():
        async with _scenario(tmp_path, {
            "whisper": {"models": ["whisper-1"], "transcribe": True},
            "chat": {"models": ["model-a"]},
        }) as (c, base, reg, regs):
            reg.model_order = ["whisper-1", "model-a"]
            reg.default_model = None
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            assert r.status_code == 404, r.text
            assert r.json()["error"]["code"] == "model_not_found"
            assert regs["whisper"]["n"] == 0
            assert regs["chat"]["n"] == 0
    _run(go())


def test_audio_fallback_rewrites_form_model(tmp_path):
    """Falling back from an unavailable whisper model to the default whisper
    model rewrites the multipart `model` field. A different whisper model is
    not chosen when it is not the default."""
    async def go():
        async with _scenario(tmp_path, {
            "whisper": {"models": ["whisper-new"], "transcribe": True},
        }, default_model="whisper-new",
           unavailable_model_policy="fallback") as (c, base, reg, regs):
            r = await c.post(base + "/audio/transcriptions",
                             **_transcribe_kwargs("whisper-missing"))
            assert r.status_code == 200, r.text
            assert r.json()["text"] == "transcript-whisper-whisper-new"
            assert regs["whisper"]["last_form"]["model"] == "whisper-new"
        (Path(tmp_path) / "config.json").unlink(missing_ok=True)
        async with _scenario(tmp_path, {
            "whisper": {"models": ["whisper-new"], "transcribe": True},
        }, default_model=None,
           unavailable_model_policy="fallback") as (c, base, reg, regs):
            r = await c.post(base + "/audio/transcriptions",
                             **_transcribe_kwargs("whisper-missing"))
            assert r.status_code == 404, r.text
            assert regs["whisper"]["n"] == 0
    _run(go())


def test_form_helpers_urlencoded_roundtrip():
    body = b"model=whisper-old&temperature=0"
    assert form_field(body, "application/x-www-form-urlencoded", "model") == "whisper-old"
    out = replace_form_field(body, "application/x-www-form-urlencoded",
                             "model", "whisper-new")
    assert form_field(out, "application/x-www-form-urlencoded", "model") == "whisper-new"
    assert b"temperature=0" in out


def test_form_helpers_multipart_roundtrip():
    boundary = "BOUND"
    body = (
        b"--BOUND\r\n"
        b'Content-Disposition: form-data; name="model"\r\n\r\n'
        b"whisper-old\r\n"
        b"--BOUND\r\n"
        b'Content-Disposition: form-data; name="file"; filename="a.mp3"\r\n'
        b"Content-Type: audio/mpeg\r\n\r\n"
        b"\x00\x01RIFFbinary\r\n"
        b"--BOUND--\r\n"
    )
    ct = 'multipart/form-data; boundary="BOUND"'
    assert form_field(body, ct, "model") == "whisper-old"
    out = replace_form_field(body, ct, "model", "whisper-new")
    assert form_field(out, ct, "model") == "whisper-new"
    # the binary file payload is untouched
    assert b"\x00\x01RIFFbinary" in out
    # boundary is still "BOUND"
    assert out.count(b"--BOUND") == 3


def test_model_capabilities_union(tmp_path):
    reg = Registry(path=Path(tmp_path) / "c.json")
    ep = reg.add("w", "http://127.0.0.1:1/v1")
    ep.online = True
    ep.models = ["whisper-1", "bge-m3"]
    ep.capabilities = {"audio": ["whisper-1"], "embedding": ["bge-m3"]}
    assert reg.model_capabilities("whisper-1") == {"audio"}
    assert reg.model_capabilities("bge-m3") == {"embedding"}
    assert reg.model_capabilities("unknown") == set()


def test_audio_default_alias_does_not_leave_the_default_model(tmp_path):
    """`model=default` on an audio request uses the default only when that
    default can do audio. It is not rewritten onto a different whisper model."""
    async def go():
        async with _scenario(tmp_path, {
            "whisper": {"models": ["whisper-1"], "transcribe": True},
            "chat": {"models": ["chat-model"]},
        }, default_model="chat-model") as (c, base, reg, regs):
            r = await c.post(base + "/audio/transcriptions",
                             **_transcribe_kwargs("default"))
            assert r.status_code == 404, r.text
            assert r.json()["error"]["code"] == "model_not_found"
            assert regs["whisper"]["n"] == 0
            assert regs["chat"]["n"] == 0
    _run(go())


# ---- upstream timeout settings -------------------------------------------

def test_proxy_timeouts_default_persist_and_floor(tmp_path):
    reg = Registry(path=Path(tmp_path) / "c.json")
    assert reg.proxy_sock_read_s == 600.0
    assert reg.proxy_total_s == 1800.0
    reg.proxy_sock_read_s = 300.0
    reg.proxy_total_s = 2400.0
    reg.save()
    reloaded = Registry(path=Path(tmp_path) / "c.json")
    assert reloaded.proxy_sock_read_s == 300.0
    assert reloaded.proxy_total_s == 2400.0

    # Values below the documented floor are clamped on load, not accepted.
    cfg = Path(tmp_path) / "floor.json"
    cfg.write_text(json.dumps({"proxy": {"sock_read_s": 10,
                                          "total_s": 10}}))
    floored = Registry(path=cfg)
    assert floored.proxy_sock_read_s == 120.0
    assert floored.proxy_total_s == 120.0


# ---- Fix 1: request-body cap (was aiohttp's 1 MiB default) ----------------

def test_large_audio_body_above_aiohttp_default_passes(tmp_path):
    """A >1 MiB multipart upload must reach the whisper endpoint."""
    async def go():
        async with _scenario(tmp_path, {
            "whisper": {"models": ["large-v3-turbo"], "transcribe": True},
        }) as (c, base, reg, regs):
            big = b"RIFF" + b"\x00" * (2 * 1024 * 1024)
            r = await c.post(base + "/audio/transcriptions",
                             data={"model": "large-v3-turbo"},
                             files={"file": ("big.wav", big, "audio/wav")})
            assert r.status_code == 200, r.text
            assert "transcript-whisper-large-v3-turbo" in r.json()["text"]
    _run(go())


def test_body_cap_rejects_over_limit(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "whisper": {"models": ["large-v3-turbo"], "transcribe": True},
        }, max_body_mb=0.01) as (c, base, reg, regs):  # ~10 KB cap
            big = b"x" * (20 * 1024)
            r = await c.post(base + "/audio/transcriptions",
                             data={"model": "large-v3-turbo"},
                             files={"file": ("big.wav", big, "audio/wav")})
            assert r.status_code == 413, r.text
            assert regs["whisper"]["n"] == 0, "must not reach upstream"
    _run(go())


def test_body_cap_off_allows_large_body(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "whisper": {"models": ["large-v3-turbo"], "transcribe": True},
        }, body_cap_enabled=False, max_body_mb=0.01) as (c, base, reg, regs):
            big = b"x" * (2 * 1024 * 1024)
            r = await c.post(base + "/audio/transcriptions",
                             data={"model": "large-v3-turbo"},
                             files={"file": ("big.wav", big, "audio/wav")})
            assert r.status_code == 200, r.text
    _run(go())


def test_body_cap_and_audio_concurrency_persisted(tmp_path):
    reg = Registry(path=Path(tmp_path) / "c.json")
    reg.body_cap_enabled = False
    reg.max_body_mb = 1024.0
    reg.max_concurrent_audio = 3
    reg.save()
    r = Registry(path=Path(tmp_path) / "c.json")
    assert r.body_cap_enabled is False
    assert r.max_body_mb == 1024.0
    assert r.max_concurrent_audio == 3
    assert r.max_body_bytes == 0, "cap off -> no bytes limit"


def test_max_body_bytes_default(tmp_path):
    reg = Registry(path=Path(tmp_path) / "c.json")
    assert reg.body_cap_enabled is True
    assert reg.max_body_bytes == int(512.0 * 1024 * 1024)


# ---- Fix 2: recognise whisper / declared audio service --------------------

def test_large_v3_turbo_detected_as_audio():
    assert detect_capabilities("large-v3-turbo") == {"audio"}
    assert detect_capabilities("whisper-large-v3-turbo") == {"audio"}


def test_audio_large_v3_turbo_routes_when_requested(tmp_path):
    """A transcription that names large-v3-turbo reaches that endpoint. The
    `default` alias does not, while the default is a chat model."""
    async def go():
        async with _scenario(tmp_path, {
            "whisper": {"models": ["large-v3-turbo"], "transcribe": True},
            "chat": {"models": ["chat-model"]},
        }, default_model="chat-model") as (c, base, reg, regs):
            r = await c.post(base + "/audio/transcriptions",
                             **_transcribe_kwargs("large-v3-turbo"))
            assert r.status_code == 200, r.text
            assert "transcript-whisper-large-v3-turbo" in r.json()["text"]
            assert regs["chat"]["n"] == 0
            r = await c.post(base + "/audio/transcriptions",
                             **_transcribe_kwargs("default"))
            assert r.status_code == 404, r.text
            assert regs["chat"]["n"] == 0
    _run(go())


def test_declared_audio_service_routes_odd_model_names(tmp_path):
    """An endpoint explicitly declared as audio routes even when its model name
    gives no heuristic hints (e.g. 'llm-small'). The default alias still does
    not leave a chat default for that model."""
    async def go():
        async with _scenario(tmp_path, {
            "whisper": {"models": ["llm-small"], "transcribe": True,
                        "service": "audio"},
            "chat": {"models": ["chat-model"], "service": "chat"},
        }, default_model="chat-model") as (c, base, reg, regs):
            r = await c.post(base + "/audio/transcriptions",
                             **_transcribe_kwargs("llm-small"))
            assert r.status_code == 200, r.text
            assert "transcript-whisper-llm-small" in r.json()["text"]
            assert regs["chat"]["n"] == 0
            r = await c.post(base + "/audio/transcriptions",
                             **_transcribe_kwargs("default"))
            assert r.status_code == 404, r.text
            assert regs["chat"]["n"] == 0
    _run(go())


def test_declared_chat_service_blocks_audio_fallback(tmp_path):
    """An endpoint declared as chat is not used for audio even if a model name
    looks like whisper."""
    async def go():
        async with _scenario(tmp_path, {
            "chat": {"models": ["whisper-1"], "service": "chat"},
        }, default_model="whisper-1") as (c, base, reg, regs):
            r = await c.post(base + "/audio/transcriptions",
                             **_transcribe_kwargs("default"))
            assert r.status_code == 404, r.text
            assert r.json()["error"]["code"] == "model_not_found"
            assert regs["chat"]["n"] == 0
    _run(go())


# ---- Fix 3B: audio jobs are serialised ------------------------------------

def test_audio_jobs_are_serialised_by_default(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "whisper": {"models": ["large-v3-turbo"], "transcribe": True,
                        "transcribe_delay": 0.25},
        }) as (c, base, reg, regs):
            async def one():
                return await c.post(base + "/audio/transcriptions",
                                    **_transcribe_kwargs("large-v3-turbo"))
            rs = await asyncio.gather(one(), one())
            assert all(r.status_code == 200 for r in rs), [r.status_code for r in rs]
            assert regs["whisper"]["max_active"] == 1, regs["whisper"]
    _run(go())


def test_audio_jobs_concurrency_configurable(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "whisper": {"models": ["large-v3-turbo"], "transcribe": True,
                        "transcribe_delay": 0.25},
        }, max_concurrent_audio=2) as (c, base, reg, regs):
            async def one():
                return await c.post(base + "/audio/transcriptions",
                                    **_transcribe_kwargs("large-v3-turbo"))
            rs = await asyncio.gather(one(), one())
            assert all(r.status_code == 200 for r in rs)
            assert regs["whisper"]["max_active"] == 2, regs["whisper"]
    _run(go())


def test_models_forwards_upstream_context_metadata(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "spark": {"models": ["glm-5"]},
        }, default_model="glm-5") as (c, base, reg, _regs):
            ep = reg.endpoints[0]
            ep.model_meta["glm-5"] = {
                "max_model_len": 131072,
                "context_length": 131072,
                "meta": {"n_ctx_train": 131072},
                "created": 123456,
            }
            r = await c.get(base + "/models")
            assert r.status_code == 200
            data = {d["id"]: d for d in r.json()["data"]}
            glm = data["glm-5"]
            assert glm["max_model_len"] == 131072
            assert glm["context_length"] == 131072
            assert glm["meta"] == {"n_ctx_train": 131072}
            assert glm["created"] == 123456
            assert glm["endpoints"] == ["spark"]
            assert glm["owned_by"] == "spark"

            # Default alias inherits context metadata too.
            default_entry = data["default"]
            assert default_entry["max_model_len"] == 131072
            assert default_entry["context_length"] == 131072
            assert default_entry["owned_by"] == "llmodem -> glm-5"
    _run(go())
