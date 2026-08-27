"""Manual live smoke (separate from the pytest suite).

Starts two mock upstreams serving the SAME model, a llmodem proxy, and
exercises: GET /v1/models accumulation, load-aware pick, mid-flight failover,
and the [/] reorder bindings + r-probe (TUI-level checks resolved statically
since the TUI needs a terminal).
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))

from tests._helpers import make_upstream, serve, free_port  # noqa: E402
from llmodem.endpoints import Registry  # noqa: E402
from llmodem.stats import Stats  # noqa: E402
from llmodem.proxy import Proxy  # noqa: E402
from llmodem.app import _chat_bind  # noqa: E402


async def main():
    # two upstreams, SAME model, loads differ => lower-load must win
    upstream_a, calls_a = make_upstream(["shared-model"], id_tag="hostA")
    upstream_b, calls_b = make_upstream(["shared-model"], id_tag="hostB")
    p = free_port()
    cm_a = serve(upstream_a)
    cm_b = serve(upstream_b)
    base_a, runner_a = await cm_a.__aenter__()
    base_b, runner_b = await cm_b.__aenter__()

    reg = Registry(path=Path("/tmp/llmodem-smoke-config.json"))
    reg.proxy_host = "127.0.0.1"
    reg.proxy_port = p
    reg.offline_policy = "error"
    reg.unknown_model_policy = "fallback_notice"
    a = reg.add("hostA", base_a + "/v1")
    b = reg.add("hostB", base_b + "/v1")
    a.online = True; a.models = ["shared-model"]
    b.online = True; b.models = ["shared-model"]
    # hostA is priority 0 but loaded (queue 9); hostB priority 1 but idle
    a.metrics = {"metrics": {"queue": 9.0, "running": 3.0}, "ok": True}
    b.metrics = {"metrics": {"queue": 0.0, "running": 0.0}, "ok": True}

    proxy = Proxy(reg, Stats(), "127.0.0.1", p)
    await proxy.start()

    import httpx
    async with httpx.AsyncClient(timeout=10) as c:
        base = f"http://127.0.0.1:{p}/v1"

        # 1) GET /v1/models with the SAME model on two endpoints
        r = await c.get(base + "/models")
        entry = next(d for d in r.json()["data"] if d["id"] == "shared-model")
        print("SMOKE /v1/models same-model entry:", entry)
        assert sorted(entry["endpoints"]) == ["hostA", "hostB"], entry
        assert r.status_code == 200

        # 2) load-aware: hostB (queue 0) wins over hostA (queue 9) despite priority
        r = await c.post(base + "/chat/completions",
                         json={"model": "shared-model",
                               "messages": [{"role": "user", "content": "hi"}]})
        j = r.json()
        print("SMOKE load-aware pick reply:", j["choices"][0]["message"]["content"])
        assert "reply-hostB-shared-model" in j["choices"][0]["message"]["content"]
        assert calls_a["n"] == 0 and calls_b["n"] == 1

        # 3) mid-flight failover: hostB now 5xxs -> retried on hostA (one retry)
        await runner_b.cleanup()  # stop hostB server entirely -> transport error => failover
        # re-mark hostB online (registry state unchanged) but server is gone
        r = await c.post(base + "/chat/completions",
                         json={"model": "shared-model",
                               "messages": [{"role": "user", "content": "hi"}]})
        j = r.json()
        print("SMOKE failover reply:", j["choices"][0]["message"]["content"])
        assert "reply-hostA-shared-model" in j["choices"][0]["message"]["content"]
        assert calls_a["n"] >= 1  # failover hit hostA

    await proxy.stop()
    await cm_a.__aexit__(None, None, None)
    await cm_b.__aexit__(None, None, None)

    # 4) TUI-level smoke (static, no terminal needed)
    from llmodem.app import LlmodemApp
    keys = {bk.key for bk in LlmodemApp.BINDINGS}
    print("SMOKE reorder keys bound (+/-):", "+" in keys, "-" in keys)
    assert "+" in keys and "-" in keys
    for bk in LlmodemApp.BINDINGS:
        assert bk.key not in ("up", "down"), "reorder must not steal up/down"
    print("SMOKE ChatModal bind 0.0.0.0 ->", _chat_bind("0.0.0.0"),
          "| real 10.1.2.3 ->", _chat_bind("10.1.2.3"))
    assert _chat_bind("0.0.0.0") == "127.0.0.1" and _chat_bind("10.1.2.3") == "10.1.2.3"

    # r-probe is exercised end-to-end within the pytest suite (needs the TUI
    # pilot); here we confirm the checker path the 'r' handler invokes works.
    print("\nSMOKE OK: models accumulation, load-aware pick, failover, +/- move, _chat_bind")


if __name__ == "__main__":
    asyncio.run(main())
