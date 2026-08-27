"""Proxy routing/rewriting/fallback/failover tests on ephemeral ports.

Each test builds its own mock upstreams on random ports and a fresh temp
config, so the whole module can run in parallel with test_checker / test_app.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from _helpers import make_upstream, serve, free_port

from llmodem.endpoints import Registry
from llmodem.stats import Stats
from llmodem.proxy import Proxy


@asynccontextmanager
async def _scenario(tmp_path, endpoints: dict, *,
                    offline_policy="error", unknown_model_policy="fallback_notice",
                    default_model=None):
    """Serve upstreams, build a registry, mark all online, start a proxy.

    `endpoints` maps name -> dict of make_upstream kwargs (models etc.).
    Yields (client, base_url, registry, registers).
    """
    reg = Registry(path=Path(tmp_path) / "config.json")
    reg.proxy_host = "127.0.0.1"
    reg.proxy_port = free_port()
    reg.offline_policy = offline_policy
    reg.unknown_model_policy = unknown_model_policy
    reg.default_model = default_model
    up_ctxs = []
    registers = {}
    try:
        for name, kwargs in endpoints.items():
            model_ids = kwargs.pop("models")
            load = kwargs.pop("load", None)
            app, register = make_upstream(model_ids, id_tag=name, **kwargs)
            cm = serve(app)
            base, runner = await cm.__aenter__()
            up_ctxs.append(cm)
            ep = reg.add(name, base + "/v1")
            registers[name] = register
            ep.online = True
            ep.models = list(model_ids)  # as the checker would discover
            if load is not None:
                q, r = load
                ep.metrics = {"metrics": {"queue": float(q), "running": float(r)}, "ok": True}
        proxy = Proxy(reg, Stats(), "127.0.0.1", reg.proxy_port)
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
                             unknown_model_policy="error") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            assert r.status_code == 404
            assert r.json()["error"]["code"] == "model_not_found"
    _run(go())


def test_unknown_model_fallback_notice(tmp_path):
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}},
                             unknown_model_policy="fallback_notice",
                             default_model="model-a") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            j = r.json()
            assert r.status_code == 200
            # upstream echoes a NOTICE marker when the fallback system message present
            assert "reply-gold-model-a" in j["choices"][0]["message"]["content"]
            assert j["model"] == "model-a"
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


def test_failover_exhausted_applies_offline_error(tmp_path):
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"], "error_status": 500},
            "spark": {"models": ["model-a"], "error_status": 500},
        }, offline_policy="error") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            assert r.status_code == 503
            assert r.json()["error"]["code"] == "endpoint_down"
            assert regs["gold"]["n"] == 1 and regs["spark"]["n"] == 1
    _run(go())


def test_failover_exhausted_applies_offline_fallback(tmp_path):
    async def go():
        # Both endpoints serving model-a fail at runtime; default model-b is
        # served by a separate healthy online endpoint -> offline fallback.
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"], "error_status": 500},
            "spark": {"models": ["model-a"], "error_status": 500},
            "healthy": {"models": ["model-b"]},
        }, offline_policy="fallback", default_model="model-b") as (c, base, reg, regs):
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            j = r.json()
            assert r.status_code == 200, r.text
            assert j["model"] == "model-b"
            assert "reply-healthy-model-b" in j["choices"][0]["message"]["content"]
            assert regs["gold"]["n"] == 1 and regs["spark"]["n"] == 1
    _run(go())


# ---- model-fallback chain (default model unreachable -> next available) ----

def test_fallback_follows_user_model_order_not_endpoint(tmp_path):
    """fallback_model_order() follows the USER model order, NOT endpoint
    priority — a model served only by a lower-priority host still comes first
    if that's where the user placed it."""
    reg = Registry(path=Path(tmp_path) / "c.json")
    reg.model_fallback_enabled = True
    gold = reg.add("gold", "http://127.0.0.1:1/v1")    # priority 0 (higher)
    spark = reg.add("spark", "http://127.0.0.1:2/v1")  # priority 1 (lower)
    gold.online = True
    gold.models = ["m1"]
    spark.online = True
    spark.models = ["m2"]
    # User deliberately puts m2 (spark-only) ABOVE m1 (gold-only), despite
    # spark being lower endpoint priority -> fallback must prefer m2.
    reg.model_order = ["m2", "m1"]
    reg.default_model = None
    assert reg.fallback_model_order() == ["m2", "m1"], reg.fallback_model_order()


def test_fallback_model_order_dedup_and_online_only(tmp_path):
    """Chain dedupes across endpoints and drops models only reachable on a down
    host; the default model still leads."""
    reg = Registry(path=Path(tmp_path) / "c.json")
    reg.model_fallback_enabled = True
    gold = reg.add("gold", "http://127.0.0.1:1/v1")
    spark = reg.add("spark", "http://127.0.0.1:2/v1")
    gold.online = True
    gold.models = ["m1", "m2"]
    spark.online = False
    spark.models = ["m2", "m3"]
    reg.model_order = ["m3", "m1", "m2"]
    reg.default_model = "m2"
    # reachable = gold only -> m1, m2 (spark-only m3 drops); default first.
    assert reg.fallback_model_order() == ["m2", "m1"], reg.fallback_model_order()


def test_default_unreachable_walks_model_chain(tmp_path):
    """With the chain enabled, a request for an unreachable/default model must
    route to the highest-priority *reachable* model instead of erroring."""
    async def go():
        # default model-x is served only by 'spark', which is DOWN. 'gold'
        # (priority 0) is online and serves model-a + model-b. The chain must
        # land on model-a (highest-priority reachable), never model-x.
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a", "model-b"]},
            "spark": {"models": ["model-x"]},
        }, offline_policy="fallback", unknown_model_policy="fallback_notice",
           default_model="model-x") as (c, base, reg, regs):
            for ep in reg.ordered():
                if ep.name == "spark":
                    ep.online = False
            reg.model_fallback_enabled = True
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            j = r.json()
            assert r.status_code == 200, r.text
            assert j["model"] == "model-a", j
            assert "reply-gold-model-a" in j["choices"][0]["message"]["content"]
            assert regs["spark"]["n"] == 0, "down default endpoint must be skipped"
    _run(go())


def test_chain_fallback_still_errors_when_nothing_reachable(tmp_path):
    """Chain enabled but no reachable model at all still yields a routing
    error (does not silently fabricate a model)."""
    async def go():
        async with _scenario(tmp_path, {
            "gold": {"models": ["model-a"]},
            "spark": {"models": ["model-x"]},
        }, offline_policy="error", unknown_model_policy="error",
           default_model="model-x") as (c, base, reg, regs):
            for ep in reg.ordered():
                ep.online = False
            reg.model_fallback_enabled = True
            r = await c.post(base + "/chat/completions", json=_chat("model-zzz"))
            assert r.status_code in (503, 404), r.text
            assert "error" in r.json()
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


def test_no_online_endpoint_504(tmp_path):
    async def go():
        async with _scenario(tmp_path, {"gold": {"models": ["model-a"]}}) as (c, base, reg, regs):
            for ep in reg.ordered():
                ep.online = False
            reg.offline_policy = "error"
            r = await c.post(base + "/chat/completions", json=_chat("model-a"))
            assert r.status_code == 503
            assert r.json()["error"]["code"] == "endpoint_down"
    _run(go())
