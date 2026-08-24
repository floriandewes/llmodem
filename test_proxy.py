"""Headless integration test: stand up two mock upstream OpenAI-compatible
servers, a llmodem proxy in front, and verify routing/rewriting/fallback.
Run: .venv/bin/python test_proxy.py
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiohttp import web  # noqa: E402
from llmodem.endpoints import Registry  # noqa: E402
from llmodem.stats import Stats  # noqa: E402
from llmodem.proxy import Proxy  # noqa: E402


# ---- mock upstreams ----
def make_upstream(port, host_model, other_models=()):
    app = web.Application()

    async def models(req):
        data = [{"id": host_model, "object": "model"}] + \
               [{"id": m, "object": "model"} for m in other_models]
        return web.json_response({"object": "list", "data": data})

    async def chat(req):
        body = await req.json()
        notice = ""
        msgs = body.get("messages") or []
        if msgs and msgs[0].get("role") == "system" and "[llmodem]" in (msgs[0].get("content") or ""):
            notice = " NOTICE"
        return web.json_response({
            "id": "mock", "object": "chat.completion", "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant",
                                                 "content": f"server[{port}] model={body['model']}{notice}"},
                         "finish_reason": "stop"}],
        })

    async def responses(req):
        body = await req.json()
        return web.json_response({
            "object": "response", "path": req.path, "model": body.get("model"),
        })

    async def metrics(req):
        return web.Response(text="# TYPE vllm:gauge\n"
                                 f'vllm:num_requests_running{{}} 1\n'
                                 f'vllm:num_requests_waiting{{}} 2\n',
                            content_type="text/plain")

    app.router.add_get("/v1/models", models)
    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_post("/v1/responses", responses)
    app.router.add_get("/metrics", metrics)
    return app


async def main():
    us1 = web.AppRunner(make_upstream(10001, "model-alpha"))
    us2 = web.AppRunner(make_upstream(10002, "model-beta", other_models=["model-alpha"]))
    await us1.setup(); s1 = web.TCPSite(us1, "127.0.0.1", 10001); await s1.start()
    await us2.setup(); s2 = web.TCPSite(us2, "127.0.0.1", 10002); await s2.start()

    # registry: gold (port 10001) is highest priority, spark (10002) second
    tmp = Path(__file__).resolve().parent / ".test-config.json"
    if tmp.exists():
        tmp.unlink()
    reg = Registry(path=tmp)
    reg.fallback_policy = "highest"
    add = lambda n, u: reg.add(n, u)  # noqa: E731
    e1 = add("gold", "http://127.0.0.1:10001/v1")
    e2 = add("spark", "http://127.0.0.1:10002/v1")
    reg.default_model = "model-alpha"

    # simulate discovered models so routing knows availability (on the SAME
    # endpoint objects the registry holds — as the real checker would)
    for ep in reg.ordered():
        if ep.name == "gold":
            ep.models = ["model-alpha"]
            ep.online = True
        elif ep.name == "spark":
            ep.models = ["model-beta", "model-alpha"]
            ep.online = True

    stats = Stats()
    proxy = Proxy(reg, stats, "127.0.0.1", 18000)
    await proxy.start()

    import httpx
    async with httpx.AsyncClient() as c:
        base = "http://127.0.0.1:18000/v1"
        # 1) model on highest-priority endpoint -> routes to gold (10001)
        r = await c.post(base + "/chat/completions",
                         json={"model": "model-alpha",
                               "messages": [{"role": "user", "content": "hi"}]})
        j = r.json()
        assert "server[10001]" in j["choices"][0]["message"]["content"], j
        assert j["model"] == "model-alpha"
        print("OK model-alpha -> gold(10001):", j["choices"][0]["message"]["content"])

        # 2) model only on lower endpoint -> routes to spark (10002)
        r = await c.post(base + "/chat/completions",
                         json={"model": "model-beta",
                               "messages": [{"role": "user", "content": "hi"}]})
        j = r.json()
        assert "server[10002]" in j["choices"][0]["message"]["content"], j
        assert j["model"] == "model-beta"
        print("OK model-beta -> spark(10002):", j["choices"][0]["message"]["content"])

        # 3) unknown model -> fallback to default model on highest endpoint
        r = await c.post(base + "/chat/completions",
                         json={"model": "weird-unknown-model",
                               "messages": [{"role": "user", "content": "hi"}]})
        j = r.json()
        assert "server[10001]" in j["choices"][0]["message"]["content"], j
        assert j["model"] == "model-alpha"
        print("OK unknown -> fallback default model-alpha on gold(10001):",
              j["choices"][0]["message"]["content"])

        # 4) GET /v1/models aggregates across endpoints
        r = await c.get(base + "/models")
        ids = {m["id"] for m in r.json()["data"]}
        assert {"model-alpha", "model-beta"} <= ids, ids
        print("OK /v1/models aggregate:", sorted(ids))

        # 5) /health
        h = (await c.get("http://127.0.0.1:18000/health")).json()
        assert h["status"] == "ok", h
        print("OK /health", h)

        # 6) passthrough forwards /v1/responses onto the upstream path
        r = await c.post(base + "/responses",
                         json={"model": "model-alpha"})
        j = r.json()
        assert r.status_code == 200, j
        assert j.get("path") == "/v1/responses", j
        print("OK passthrough /v1/responses ->", j["path"])

        # 7) gold down, spark still has model-alpha -> traffic goes to spark
        for ep in reg.ordered():
            if ep.name == "gold":
                ep.online = False
        r = await c.post(base + "/chat/completions",
                         json={"model": "model-alpha",
                               "messages": [{"role": "user", "content": "hi"}]})
        j = r.json()
        assert "server[10002]" in j["choices"][0]["message"]["content"], j
        print("OK model-alpha with gold DOWN -> spark(10002)")

        # 8) both down, offline_policy=error -> 503, nothing forwarded
        for ep in reg.ordered():
            ep.online = False
        reg.offline_policy = "error"
        r = await c.post(base + "/chat/completions",
                         json={"model": "model-alpha",
                               "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 503, r.text
        err = r.json()["error"]
        assert err["code"] == "endpoint_down", err
        print("OK both DOWN + offline=error -> 503 endpoint_down")

        # 9) both down, offline_policy=message -> synthetic chat 200
        reg.offline_policy = "message"
        r = await c.post(base + "/chat/completions",
                         json={"model": "model-alpha",
                               "messages": [{"role": "user", "content": "hi"}]})
        j = r.json()
        assert r.status_code == 200, j
        assert "currently down" in j["choices"][0]["message"]["content"]
        print("OK both DOWN + offline=message -> synthetic assistant text")

        # 10) both down, offline_policy=fallback, gold back online as default
        for ep in reg.ordered():
            ep.online = (ep.name == "gold")
        reg.offline_policy = "fallback"
        r = await c.post(base + "/chat/completions",
                         json={"model": "model-beta",  # only spark has this, spark is down
                               "messages": [{"role": "user", "content": "hi"}]})
        j = r.json()
        assert r.status_code == 200, j
        assert "server[10001]" in j["choices"][0]["message"]["content"], j
        assert j["model"] == "model-alpha"
        print("OK model-beta DOWN + offline=fallback -> gold default model-alpha")

        # restore both online for unknown-model cases
        for ep in reg.ordered():
            ep.online = True

        # 11) unknown model, unknown_model_policy=error -> 404
        reg.unknown_model_policy = "error"
        r = await c.post(base + "/chat/completions",
                         json={"model": "weird-unknown-model",
                               "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 404, r.text
        err = r.json()["error"]
        assert err["code"] == "model_not_found", err
        print("OK unknown + policy=error -> 404 model_not_found")

        # 12) unknown model, fallback_notice inserts a system message
        reg.unknown_model_policy = "fallback_notice"
        r = await c.post(base + "/chat/completions",
                         json={"model": "weird-unknown-model",
                               "messages": [{"role": "user", "content": "hi"}]})
        j = r.json()
        assert r.status_code == 200, j
        assert "NOTICE" in j["choices"][0]["message"]["content"], j
        assert j["model"] == "model-alpha"
        print("OK unknown + fallback_notice -> default model with agent notice")

    await proxy.stop()
    await us1.cleanup(); await us2.cleanup()
    if tmp.exists():
        tmp.unlink()

    print("\nall proxy routing tests passed")
    print("stats recorded:")
    for s in stats.all_stats():
        print(f"  {s.name}: reqs={s.requests} errs={s.errors}")


asyncio.run(main())
