"""Park follows the GLM and DeepSeek rank-park patches.

POST /admin/park sheds spark-sgta and spark-s0. The model stays registered.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from llmodem.control import ControlClient, ControlError
from llmodem.endpoints import Registry
from llmodem.park import (PARK_TIMEOUT_S, ParkError, admin_park_url,
                          admin_resident_url, default_post, park_admin,
                          park_body, park_model)

BODY = b'{"nodes":["spark-sgta","spark-s0"],"holder":"llmodem"}'
OK = '{"ok":true,"mask":3,"resident_mask":0,"mem_available":9}'


def _registry(tmp_path) -> tuple[Registry, object]:
    reg = Registry(path=Path(tmp_path) / "config.json")
    ep = reg.add("glm", "http://10.10.1.101:8888/v1")
    ep.models = ["GLM-5.3"]
    ep.online = True
    return reg, ep


def test_admin_url_strips_v1():
    assert admin_park_url("http://10.10.1.101:8888/v1") == (
        "http://10.10.1.101:8888/admin/park")
    assert admin_resident_url("http://10.10.1.101:8888/v1") == (
        "http://10.10.1.101:8888/admin/resident")
    assert park_body() == BODY


def test_park_posts_both_ranks_and_keeps_the_model(tmp_path):
    reg, ep = _registry(tmp_path)
    calls = []

    def post(url, body, token, timeout):
        calls.append((url, body, token, timeout))
        return 200, OK

    result = park_model(reg, "GLM-5.3", token="tok", post=post,
                        sleep=lambda _s: (_ for _ in ()).throw(
                            AssertionError("success must not retry")))
    assert calls == [(
        "http://10.10.1.101:8888/admin/park", BODY, "tok", PARK_TIMEOUT_S)]
    assert result["parked"][0]["resident_mask"] == 0
    assert result["parked"][0]["mask"] == 3
    assert ep.models == ["GLM-5.3"]
    assert [e.name for e in reg.ordered()] == ["glm"]
    assert "GLM-5.3" in reg.ordered_models()


def test_busy_status_is_retried_then_accepted(tmp_path):
    reg, ep = _registry(tmp_path)
    seen = {"n": 0}
    sleeps = []

    def post(url, body, token, timeout):
        seen["n"] += 1
        if seen["n"] == 1:
            return 503, '{"error":{"message":"the sparks are busy; retry"}}'
        if seen["n"] == 2:
            return 409, ""
        return 200, OK

    park_model(reg, "GLM-5.3", token="tok", post=post, sleep=sleeps.append)
    assert seen["n"] == 3
    assert sleeps == [3.0, 3.0]
    assert ep.models == ["GLM-5.3"]


def test_not_up_does_not_retry_or_delete(tmp_path):
    reg, ep = _registry(tmp_path)
    seen = {"n": 0}

    def post(url, body, token, timeout):
        seen["n"] += 1
        return None, ""

    with pytest.raises(ParkError, match="is not up") as ei:
        park_model(reg, "GLM-5.3", token="tok", post=post)
    assert ei.value.code == "not_up"
    assert seen["n"] == 1
    assert ep.models == ["GLM-5.3"]
    assert reg.get(ep.id) is ep


def test_server_error_is_not_retried_and_model_remains(tmp_path):
    reg, ep = _registry(tmp_path)
    seen = {"n": 0}

    def post(url, body, token, timeout):
        seen["n"] += 1
        return 500, ('{"error":{"message":"rank park failed; '
                     'the process is still up"}}')

    with pytest.raises(ParkError, match="process is still up") as ei:
        park_model(reg, "GLM-5.3", token="tok", post=post)
    assert ei.value.status == 500
    assert seen["n"] == 1
    assert ep.models == ["GLM-5.3"]


def test_exhausted_busy_reports_stayed_busy():
    seen = {"n": 0}

    def post(url, body, token, timeout):
        seen["n"] += 1
        return 503, '{"error":{"message":"the sparks are busy; retry"}}'

    with pytest.raises(ParkError, match="stayed busy") as ei:
        park_admin("http://10.10.1.101:8890/admin/park", token="tok",
                   post=post, sleep=lambda _s: None, attempts=2)
    assert ei.value.code == "park_busy"
    assert seen["n"] == 2


def test_missing_token_omits_authorization(monkeypatch):
    captured = {}

    class Response:
        status_code = 401
        text = '{"error":{"message":"park token required"}}'

    class Client:
        def __init__(self, timeout):
            captured["timeout"] = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, content, headers):
            captured["headers"] = dict(headers)
            captured["content"] = content
            return Response()

    monkeypatch.setattr("llmodem.park.httpx.Client", Client)
    status, text = default_post(
        "http://10.10.1.101:8888/admin/park", park_body(), "", PARK_TIMEOUT_S)
    assert status == 401 and "park token required" in text
    assert captured["content"] == BODY
    assert captured["headers"]["Content-Type"] == "application/json"
    assert "Authorization" not in captured["headers"]

    class Ok(Response):
        status_code = 200
        text = OK

    Client.post = lambda self, url, content, headers: captured.update(
        auth=dict(headers)) or Ok()
    default_post("http://10.10.1.101:8888/admin/park", BODY, "s3cret",
                 PARK_TIMEOUT_S)
    assert captured["auth"]["Authorization"] == "Bearer s3cret"


def test_two_endpoints_are_both_parked(tmp_path):
    reg, glm = _registry(tmp_path)
    ds = reg.add("deepseek", "http://10.10.1.101:8890/v1")
    ds.models = ["GLM-5.3"]
    urls = []

    def post(url, body, token, timeout):
        urls.append(url)
        assert body == BODY
        return 200, OK

    park_model(reg, "GLM-5.3", token="tok", post=post)
    assert urls == [
        "http://10.10.1.101:8888/admin/park",
        "http://10.10.1.101:8890/admin/park",
    ]
    assert glm.models == ["GLM-5.3"] and ds.models == ["GLM-5.3"]
    assert len(reg.ordered()) == 2


def test_management_park_route_keeps_the_model(tmp_path, monkeypatch):
    from llmodem.checker import Checker
    from llmodem.control_service import ControlService
    from llmodem.logbuf import LogBuffer
    from llmodem.management import ManagementServer
    from llmodem.proxy import Proxy
    from llmodem.stats import Stats
    from _helpers import free_port

    reg, ep = _registry(tmp_path)

    def fake(registry, model, **_kwargs):
        assert model == "GLM-5.3"
        assert registry.get(ep.id).models == ["GLM-5.3"]
        return {"model": model, "parked": [{"endpoint": "glm",
                                            "resident_mask": 0}]}

    monkeypatch.setattr("llmodem.control_service.run_park", fake)
    stats = Stats()
    svc = ControlService(
        reg, stats, Proxy(reg, stats, "127.0.0.1", free_port()),
        Checker(reg), LogBuffer(), asyncio.Event())
    port = free_port()
    server = ManagementServer(svc, host="127.0.0.1", port=port)

    async def go():
        await server.start()
        client = ControlClient("127.0.0.1", port, timeout=5)
        try:
            # The sync client must not run on the server loop, or the
            # handler never gets a turn.
            result = await asyncio.to_thread(client.park_model, "GLM-5.3")
        finally:
            client.close()
            await server.stop()
        assert result["model"] == "GLM-5.3"
        assert result["parked"][0]["resident_mask"] == 0

    asyncio.run(go())
    assert ep.models == ["GLM-5.3"]
    assert [e.id for e in reg.ordered()] == [ep.id]


def test_service_maps_missing_model(tmp_path):
    from llmodem.control_service import ControlService
    from llmodem.checker import Checker
    from llmodem.logbuf import LogBuffer
    from llmodem.proxy import Proxy
    from llmodem.stats import Stats
    from _helpers import free_port

    reg, ep = _registry(tmp_path)
    stats = Stats()
    svc = ControlService(
        reg, stats, Proxy(reg, stats, "127.0.0.1", free_port()),
        Checker(reg), LogBuffer(), asyncio.Event())
    with pytest.raises(ControlError) as ei:
        svc.park_model("other")
    assert ei.value.status == 404
    assert ep.models == ["GLM-5.3"]


def test_request_error_is_not_up(monkeypatch):
    def boom(*_args, **_kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx.Client, "post", boom)
    status, text = default_post("http://10.10.1.101:8888/admin/park", BODY,
                                "tok", 1.0)
    assert status is None and text == ""


def test_inkling_and_qwen_ports_stay_on_the_requested_model():
    from llmodem.proxy import _spark_park_endpoint

    class Ep:
        def __init__(self, url):
            self.base_url = url

    assert _spark_park_endpoint(Ep("http://10.10.1.101:8888/v1"))
    assert _spark_park_endpoint(Ep("http://10.10.1.101:8889/v1"))
    assert _spark_park_endpoint(Ep("http://10.10.1.101:8890/v1"))
    assert _spark_park_endpoint(Ep("http://10.10.1.101:8891/v1"))
    assert not _spark_park_endpoint(Ep("http://10.10.1.11:8002/v1"))


def test_endpoint_park_token_per_endpoint_and_env_fallback(tmp_path, monkeypatch):
    cfg = Path(tmp_path) / "config.json"
    reg = Registry(path=cfg)
    ep1 = reg.add("glm", "http://10.10.1.101:8888/v1", park_token="tok-glm")
    ep1.models = ["GLM-5.3"]
    ep2 = reg.add("ds", "http://10.10.1.101:8890/v1")
    ep2.models = ["GLM-5.3"]

    reloaded = Registry(path=cfg)
    assert reloaded.get(ep1.id).park_token == "tok-glm"
    assert reloaded.get(ep2.id).park_token == ""

    monkeypatch.setenv("TF_PARK_TOKEN", "tok-env")
    seen = []

    def post(url, body, token, timeout):
        seen.append((url, token))
        return 200, OK

    park_model(reg, "GLM-5.3", post=post)
    assert seen == [
        ("http://10.10.1.101:8888/admin/park", "tok-glm"),
        ("http://10.10.1.101:8890/admin/park", "tok-env"),
    ]

    seen.clear()
    park_model(reg, "GLM-5.3", token="override", post=post)
    assert seen == [
        ("http://10.10.1.101:8888/admin/park", "override"),
        ("http://10.10.1.101:8890/admin/park", "override"),
    ]


def test_park_state_tracks_park_and_restores_on_error(tmp_path):
    reg, ep = _registry(tmp_path)
    ep.park_state = "active"
    seen_during = []

    def post_ok(url, body, token, timeout):
        seen_during.append(ep.park_state)
        return 200, OK

    park_model(reg, "GLM-5.3", token="tok", post=post_ok)
    assert seen_during == ["parking"]
    assert ep.park_state == "parked"
    assert reg.model_park_state("GLM-5.3") == "parked"

    def post_fail(url, body, token, timeout):
        return 500, '{"error":{"message":"boom"}}'

    with pytest.raises(ParkError):
        park_model(reg, "GLM-5.3", token="tok", post=post_fail)
    assert ep.park_state == "parked"


def test_model_park_state_aggregation(tmp_path):
    reg = Registry(path=Path(tmp_path) / "config.json")
    e1 = reg.add("ep1", "http://127.0.0.1:8888/v1")
    e2 = reg.add("ep2", "http://127.0.0.1:8890/v1")
    e1.models = ["GLM"]
    e2.models = ["GLM"]
    assert reg.model_park_state("GLM") == "offline"

    e1.online = True
    e2.online = True
    # Online endpoints that are not parked default to active.
    assert reg.model_park_state("GLM") == "active"

    e1.park_state = "parked"
    assert reg.model_park_state("GLM") == "parked (1/2)"

    # Down endpoint is ignored when aggregating online endpoints -> all online parked.
    e2.online = False
    assert reg.model_park_state("GLM") == "parked"

    # Both endpoints down while model is still known -> offline.
    e1.online = False
    assert reg.model_park_state("GLM") == "offline"

    e1.online = True
    e2.online = True
    e2.park_state = "parked"
    assert reg.model_park_state("GLM") == "parked"

    e2.park_state = "loading"
    assert reg.model_park_state("GLM") == "parked"

    e1.park_state = "parking"
    assert reg.model_park_state("GLM") == "parked (1/2)"

    reg.set_model_enabled("GLM", False)
    assert reg.model_park_state("GLM") == "disabled"


def test_model_window_state_follows_endpoint_health(tmp_path):
    """Window state is active only while an endpoint serving the model is up.

    An available model on an online endpoint is active even when no resident
    probe has set park_state. A stale park_state of "active" does not keep a
    model active after that endpoint goes down.
    """
    reg = Registry(path=Path(tmp_path) / "config.json")
    down = reg.add("down", "http://127.0.0.1:8888/v1")
    up = reg.add("up", "http://127.0.0.1:8890/v1")
    down.models = ["only-down", "shared"]
    up.models = ["only-up", "shared"]
    down.park_state = "active"
    up.park_state = None
    down.online = False
    up.online = True

    assert reg.model_window_state("only-down") == "offline"
    assert reg.model_window_state("only-up") == "active"
    assert reg.model_window_state("shared") == "active"
    assert down.models == ["only-down", "shared"]

    up.park_state = "parked"
    assert reg.model_window_state("only-up") == "parked"
    up.park_state = None
    assert reg.model_window_state("only-up") == "active"

    down.park_state = None
    down.online = True
    assert reg.model_window_state("only-down") == "active"

    up.online = False
    down.online = False
    assert reg.model_window_state("shared") == "offline"
    assert reg.model_window_state("only-up") == "offline"

    # Still checking, or not yet up, is not active either.
    down.online = None
    assert reg.model_window_state("only-down") == "offline"

    reg.set_model_enabled("only-down", False)
    down.online = False
    assert reg.model_window_state("only-down") == "disabled"
def test_checker_polls_get_admin_resident_for_parked_models(tmp_path):
    """Status is GET /admin/resident. GET /admin/park is not a route."""
    from aiohttp import web
    from _helpers import serve
    from llmodem.checker import Checker

    state = {
        "body": {"resident_mask": 0, "generating": 0, "lock": False},
        "status": 200,
        "resident_gets": 0,
        "park_gets": 0,
        "auth": None,
    }

    async def models_h(_req):
        return web.json_response({"object": "list", "data": [{"id": "GLM-5.3"}]})

    async def metrics_h(_req):
        return web.Response(text="vllm:num_requests_running 0\n")

    async def resident_h(req):
        state["resident_gets"] += 1
        state["auth"] = req.headers.get("Authorization")
        if state["status"] != 200:
            return web.Response(status=state["status"])
        return web.json_response(state["body"])

    async def admin_park_h(_req):
        state["park_gets"] += 1
        return web.Response(status=500, text="GET /admin/park must not be polled")

    app = web.Application()
    app.router.add_get("/v1/models", models_h)
    app.router.add_get("/metrics", metrics_h)
    app.router.add_get("/admin/resident", resident_h)
    app.router.add_get("/admin/park", admin_park_h)

    async def go():
        async with serve(app) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "config.json")
            ep = reg.add("glm", base + "/v1", park_token="tok")
            other = reg.add("cloud", "http://127.0.0.1:9/v1")
            checker = Checker(reg)
            try:
                # GLM shape: mask 0 is parked, even with generating and lock.
                assert await checker._poll_resident(ep) is True
                assert ep.park_state == "parked"
                assert state["auth"] == "Bearer tok"
                assert state["park_gets"] == 0

                # A non-park endpoint is not polled.
                assert await checker._poll_resident(other) is False
                assert state["resident_gets"] == 1

                # Non-zero mask is active. Resident status wins over metrics.
                ep.metrics = {"metrics": {"resident_mask": 0}}
                state["body"] = {"resident_mask": 3, "generating": 1, "lock": True}
                assert await checker._poll_resident(ep) is True
                assert ep.park_state == "active"

                # DeepSeek omits generating. Mask 0 is still parked.
                state["body"] = {"resident_mask": 0, "lock": False}
                assert await checker._poll_resident(ep) is True
                assert ep.park_state == "parked"

                # 404 does not stop the next poll, and does not clear a known state.
                ep.metrics = {}
                state["status"] = 404
                assert await checker._poll_resident(ep) is False
                assert ep.park_state == "parked"
                state["status"] = 200
                state["body"] = {"resident_mask": 3, "lock": False}
                assert await checker._poll_resident(ep) is True
                assert ep.park_state == "active"
                assert state["park_gets"] == 0

                # No resident body: fall back to a scraped resident_mask.
                state["status"] = 404
                ep.metrics = {"metrics": {"resident_mask": 0}}
                assert await checker._poll_resident(ep) is True
                assert ep.park_state == "parked"

                # A reload in flight stays "loading" until the request finishes.
                ep.park_state = "loading"
                state["status"] = 200
                state["body"] = {"resident_mask": 0, "lock": False}
                assert await checker._poll_resident(ep) is False
                assert ep.park_state == "loading"
            finally:
                await checker.stop()

    asyncio.run(go())


def test_resident_poll_repeats_on_the_check_interval(tmp_path):
    from aiohttp import web
    from _helpers import serve
    from llmodem.checker import Checker

    hits = {"resident": 0, "park": 0}

    async def resident_h(_req):
        hits["resident"] += 1
        return web.json_response({"resident_mask": 0, "generating": 0, "lock": False})

    async def admin_park_h(_req):
        hits["park"] += 1
        return web.Response(status=404)

    async def models_h(_req):
        return web.json_response({"object": "list", "data": [{"id": "GLM-5.3"}]})

    app = web.Application()
    app.router.add_get("/admin/resident", resident_h)
    app.router.add_get("/admin/park", admin_park_h)
    app.router.add_get("/v1/models", models_h)

    async def metrics_h(_req):
        return web.Response(text="\n")

    app.router.add_get("/metrics", metrics_h)

    async def go():
        async with serve(app) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "config.json")
            ep = reg.add("glm", base + "/v1", park_token="tok")
            ep.extra["check_interval_s"] = 0.05
            checker = Checker(reg)
            await checker.start()
            try:
                for _ in range(50):
                    if hits["resident"] >= 2:
                        break
                    await asyncio.sleep(0.02)
                assert hits["resident"] >= 2
                assert hits["park"] == 0
                assert ep.park_state == "parked"
            finally:
                await checker.stop()

    asyncio.run(go())


def test_proxy_updates_park_state_on_503_and_200(tmp_path, monkeypatch):
    from aiohttp import web
    from _helpers import free_port, serve
    from llmodem.proxy import Proxy
    from llmodem.stats import Stats

    monkeypatch.setattr("llmodem.proxy._spark_park_endpoint", lambda _ep: True)
    calls = {"n": 0}
    seen_during_503 = []
    ep_ref = []

    async def models_h(_req):
        return web.json_response({"object": "list", "data": [{"id": "GLM-5.3"}]})

    async def chat_h(_req):
        calls["n"] += 1
        if calls["n"] == 1:
            return web.json_response(
                {"error": {"message": "parked; loading"}},
                status=503,
                headers={"Retry-After": "0.05"},
            )
        seen_during_503.append(ep_ref[0].park_state)
        return web.json_response({
            "id": "1",
            "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
        })

    upstream = web.Application()
    upstream.router.add_get("/v1/models", models_h)
    upstream.router.add_post("/v1/chat/completions", chat_h)

    async def go():
        async with serve(upstream) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "config.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            ep = reg.add("glm", base + "/v1", park_token="tok")
            ep.online = True
            ep.models = ["GLM-5.3"]
            ep.park_state = "parked"
            ep_ref.append(ep)

            proxy = Proxy(reg, Stats(), reg.proxy_host, reg.proxy_port)
            await proxy.start()
            try:
                async with httpx.AsyncClient(timeout=10.0) as c:
                    r = await c.post(
                        f"http://127.0.0.1:{reg.proxy_port}/v1/chat/completions",
                        json={"model": "GLM-5.3", "messages": [{"role": "user", "content": "hi"}]},
                    )
                    assert r.status_code == 200, r.text
            finally:
                await proxy.stop()
            assert seen_during_503 == ["loading"]
            assert ep.park_state == "active"

    asyncio.run(go())


def test_parse_park_status_handles_glm_high_bits_and_metric_floats():
    from llmodem.park import parse_park_status

    assert parse_park_status({"resident_mask": 0}) == "parked"
    # GLM initializes unused upper bits of u32 to 1 -> 0xfffffffc when ranks 0..1 parked.
    assert parse_park_status({"resident_mask": 4294967292}) == "parked"
    assert parse_park_status({"resident_mask": 3}) == "active"
    assert parse_park_status({"resident_mask": 1}) == "active"
    assert parse_park_status({"resident_mask": 4}) == "active"
    assert parse_park_status({"parked": True}) == "parked"
    assert parse_park_status({"parked": False}) == "active"
    assert parse_park_status({"parked": 1.0}) == "parked"
    assert parse_park_status({"parked": 0.0}) == "active"
    assert parse_park_status({"parked": 1.0, "resident_mask": 3}) == "parked"


def test_checker_falls_back_to_metrics_on_401_without_spam(tmp_path):
    """When /admin/resident returns 401 and no park_token is set, /v1/metrics
    propagates tensorfold:parked on the fast park cadence without 401 spam."""
    from aiohttp import web
    from _helpers import serve
    from llmodem.checker import Checker

    hits = {"resident": 0, "metrics": 0, "parked": 1}

    async def models_h(_req):
        return web.json_response({"object": "list", "data": [{"id": "DeepSeek"}]})

    async def metrics_h(_req):
        hits["metrics"] += 1
        val = hits["parked"]
        mask = 0 if val else 3
        return web.Response(
            text=(
                "tensorfold:requests_running 0\n"
                "tensorfold:engine_parked 0\n"
                f"tensorfold:parked {val}\n"
                f"tensorfold:resident_mask {mask}\n"
            )
        )

    async def resident_h(_req):
        hits["resident"] += 1
        return web.json_response({"error": {"message": "park token required"}}, status=401)

    app = web.Application()
    app.router.add_get("/v1/models", models_h)
    app.router.add_get("/v1/metrics", metrics_h)
    app.router.add_get("/admin/resident", resident_h)

    async def go():
        async with serve(app) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "config.json")
            ep = reg.add("dsv41", base + "/v1")
            # Force park-endpoint recognition for ephemeral test port
            ep.extra["park_check_interval_s"] = 0.05
            from unittest.mock import patch
            checker = Checker(reg)
            try:
                with patch("llmodem.checker.is_park_endpoint", return_value=True):
                    assert await checker._poll_resident(ep) is True
                    assert ep.park_state == "parked"
                    assert hits["resident"] == 1
                    assert hits["metrics"] == 1

                    # Second poll within 30s backoff uses /v1/metrics without hitting /admin/resident again.
                    hits["parked"] = 0
                    assert await checker._poll_resident(ep) is True
                    assert ep.park_state == "active"
                    assert hits["resident"] == 1
                    assert hits["metrics"] == 2
            finally:
                await checker.stop()

    asyncio.run(go())


def test_metrics_extract_does_not_confuse_engine_parked_with_parked():
    """tensorfold:engine_parked 0 must not shadow tensorfold:parked 1."""
    from llmodem import metrics as metrics_mod
    from llmodem.park import parse_park_status

    text = (
        "tensorfold:engine_parked 0\n"
        "tensorfold:parked 1\n"
        "tensorfold:resident_mask 0\n"
    )
    info = metrics_mod._extract(metrics_mod._parse_metrics_text(text))
    m = info["metrics"]
    assert m["engine_parked"] == 0.0
    assert m["parked"] == 1.0
    assert m["resident_mask"] == 0.0
    assert parse_park_status(m) == "parked"

    text_idle_unload = (
        "tensorfold:engine_parked 1\n"
        "tensorfold:parked 0\n"
        "tensorfold:resident_mask 0\n"
    )
    m2 = metrics_mod._extract(metrics_mod._parse_metrics_text(text_idle_unload))["metrics"]
    assert parse_park_status(m2) == "parked"
