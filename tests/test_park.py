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
from llmodem.park import (PARK_TIMEOUT_S, ParkError, admin_park_url, default_post,
                          park_admin, park_body, park_model)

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
