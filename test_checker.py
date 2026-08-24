"""Headless check of checker + prometheus scraping against a mock endpoint."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiohttp import web  # noqa: E402
from llmodem.endpoints import Registry  # noqa: E402
from llmodem.checker import Checker  # noqa: E402

TMP = Path(__file__).resolve().parent / ".test-config.json"
if TMP.exists():
    TMP.unlink()


def make_app():
    app = web.Application()
    async def models(req):
        return web.json_response({"object": "list", "data": [
            {"id": "qwen2.5-vl-7b", "object": "model"},
            {"id": "bge-m3", "object": "model"},
            {"id": "deepseek-v4-flash-0731", "object": "model"},
        ]})
    async def metrics(req):
        return web.Response(text=(
            "# HELP vllm:num_requests_running Running requests\n"
            "# TYPE vllm:num_requests_running gauge\n"
            'vllm:num_requests_running{} 3\n'
            'vllm:num_requests_waiting{} 2\n'
            'vllm:iteration_tokens_total{model="x"} 120\n'
            'nv_gpu_utilization{gpu="0"} 87.5\n'
        ), content_type="text/plain")
    app.router.add_get("/v1/models", models)
    app.router.add_get("/metrics", metrics)
    return app


async def main():
    runner = web.AppRunner(make_app())
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 10003).start()

    reg = Registry(path=TMP)
    ep = reg.add("mock", "http://127.0.0.1:10003/v1")
    state = []
    checker = Checker(reg, on_update=lambda: state.append(1))
    await checker._check(ep)

    assert ep.online is True, ep.last_error
    assert ep.latency_ms is not None
    print("PASS endpoint online, latency %.0fms" % ep.latency_ms)
    print("PASS models discovered:", sorted(ep.models))
    assert "qwen2.5-vl-7b" in ep.models
    assert set(ep.capabilities) == {"vision", "embedding"}, ep.capabilities
    print("PASS capabilities detected:", ep.capabilities)
    assert ep.metrics.get("ok"), ep.metrics
    m = ep.metrics["metrics"]
    print("PASS prometheus metrics:", m)
    assert m["running"] == 3.0
    assert m["queue"] == 2.0
    assert m["tokens_s"] == 120.0
    assert m["gpu_util"] == 87.5
    checker._emit()  # _loop calls _check then _emit; test the emit hook separately
    assert state == [1], "on_update callback not fired"

    await runner.cleanup()
    if TMP.exists():
        TMP.unlink()
    print("\nchecker + metrics tests passed")


asyncio.run(main())
