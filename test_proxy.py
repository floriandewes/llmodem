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
        return web.json_response({
            "id": "mock", "object": "chat.completion", "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant",
                                                 "content": f"server[{port}] model={body['model']}"},
                         "finish_reason": "stop"}],
        })

    async def metrics(req):
        return web.Response(text="# TYPE vllm:gauge\n"
                                 f'vllm:num_requests_running{{}} 1\n'
                                 f'vllm:num_requests_waiting{{}} 2\n',
                            content_type="text/plain")

    app.router.add_get("/v1/models", models)
    app.router.add_post("/v1/chat/completions", chat)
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
        elif ep.name == "spark":
            ep.models = ["model-beta", "model-alpha"]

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

    await proxy.stop()
    await us1.cleanup(); await us2.cleanup()
    if tmp.exists():
        tmp.unlink()

    print("\nall proxy routing tests passed")
    print("stats recorded:")
    for s in stats.all_stats():
        print(f"  {s.name}: reqs={s.requests} errs={s.errors}")


asyncio.run(main())
