"""Web UI/BFF tests: static assets, login/session/CSRF, CRUD, and chat stream."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

from _helpers import free_port, make_upstream, serve

from llmodem.control_service import ControlService
from llmodem.endpoints import Registry
from llmodem.logbuf import LogBuffer
from llmodem.proxy import Proxy
from llmodem.stats import Stats
from llmodem.web import WebServer


class _StubProxy:
    def update_limits(self) -> None:
        pass


class _StubChecker:
    def on_endpoints_changed(self) -> None:
        pass

    async def _check(self, ep) -> None:
        ep.online = True
        ep.last_error = None
        ep.models = list(getattr(ep, "models", []) or ["model-alpha"])
        ep.capabilities = {}
        ep.sync_auto_name()


def _service(reg: Registry) -> ControlService:
    return ControlService(
        reg, Stats(), _StubProxy(), _StubChecker(), LogBuffer(),
        asyncio.Event())


def _run(coro):
    return asyncio.run(coro)


def _make_reg(tmp_path, *, token="", require=False):
    cfg = Path(tmp_path) / "config.json"
    reg = Registry(path=cfg)
    reg.web_host = "127.0.0.1"
    reg.web_port = 0
    reg.web_token = token
    reg.web_token_required = require
    return reg


def test_web_static_assets_and_security_headers(tmp_path):
    async def go():
        reg = _make_reg(tmp_path)
        ws = WebServer(_service(reg), port=0)
        await ws.start()
        try:
            async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{ws.port}") as c:
                r = await c.get("/")
                assert r.status_code == 200
                assert "text/html" in r.headers["content-type"]
                assert "llmodem" in r.text
                assert "/static/styles.css" in r.text
                assert "not sent to a different model" in r.text
                assert "next reachable model" not in r.text
                js = await c.get("/static/app.js")
                assert js.status_code == 200
                assert "Clear default" in js.text
                assert "next model in order" not in js.text
                assert "pico.min.css" not in r.text
                assert "Content-Security-Policy" in r.headers
                assert r.headers["X-Content-Type-Options"] == "nosniff"
                assert 'id="endpoint-park-token"' in r.text
                assert "<th>State</th>" in r.text

                r = await c.get("/static/app.js")
                assert r.status_code == 200
                assert "endpoint-park-token" in r.text
                assert "modelParkState" in r.text

                r = await c.get("/static/styles.css")
                assert r.status_code == 200
                assert "--bg:" in r.text
                r = await c.get("/static/pico.min.css")
                assert r.status_code == 404

                r = await c.get("/ui/health")
                assert r.status_code == 200
                assert r.json()["status"] == "ok"
                assert "web" in r.json()
        finally:
            await ws.stop()
    _run(go())


def test_web_login_csrf_and_crud(tmp_path):
    async def go():
        reg = _make_reg(tmp_path, token="secret", require=True)
        ws = WebServer(_service(reg), port=0)
        await ws.start()
        try:
            async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{ws.port}") as c:
                # unauthenticated
                r = await c.get("/ui/api/session")
                assert r.json()["authenticated"] is False
                r = await c.get("/ui/api/state")
                assert r.status_code == 401

                # wrong then right login
                r = await c.post("/ui/api/login", json={"token": "nope"})
                assert r.status_code == 401
                r = await c.post("/ui/api/login", json={"token": "secret"})
                assert r.status_code == 200
                csrf = r.json()["csrf_token"]
                assert csrf
                r = await c.get("/ui/api/state")
                assert r.status_code == 200

                # mutation without CSRF is rejected
                r = await c.post("/ui/api/endpoints", json={
                    "name": "mockup", "url": "http://127.0.0.1:1/v1"})
                assert r.status_code == 403

                r = await c.post("/ui/api/endpoints", headers={
                    "X-CSRF-Token": csrf}, json={
                    "name": "mockup", "url": "http://127.0.0.1:1/v1",
                    "park_token": "park-secret-1"})
                assert r.status_code == 201, r.text
                ep = r.json()
                assert ep["name"] == "mockup"
                assert ep["park_token"] == "park-secret-1"

                r = await c.patch(f"/ui/api/endpoints/{ep['id']}", headers={
                    "X-CSRF-Token": csrf}, json={
                    "park_token": "park-secret-2"})
                assert r.status_code == 200, r.text
                assert r.json()["park_token"] == "park-secret-2"
                assert reg.get(ep["id"]).park_token == "park-secret-2"

                r = await c.post("/ui/api/default-model", headers={
                    "X-CSRF-Token": csrf}, json={"model": "model-alpha"})
                assert r.status_code == 200
                assert r.json()["default_model"] == "model-alpha"
                r = await c.post("/ui/api/default-model", headers={
                    "X-CSRF-Token": csrf}, json={"model": None})
                assert r.status_code == 200, r.text
                assert r.json()["default_model"] is None
                assert (await c.get("/ui/api/state")).json()["registry"]["default_model"] is None
                r = await c.post("/ui/api/default-model", headers={
                    "X-CSRF-Token": csrf}, json={})
                assert r.status_code == 400
                r = await c.post("/ui/api/default-model", headers={
                    "X-CSRF-Token": csrf}, json={"model": "model-alpha"})
                assert r.status_code == 200
                assert r.json()["default_model"] == "model-alpha"

                r = await c.post("/ui/api/models/enabled", headers={
                    "X-CSRF-Token": csrf}, json={
                    "model": "model-alpha", "enabled": False})
                assert r.status_code == 200, r.text
                assert r.json()["enabled"] is False
                assert r.json()["disabled_models"] == ["model-alpha"]
                assert r.json()["default_model"] == "model-alpha"
                r = await c.get("/ui/api/state")
                assert r.json()["registry"]["disabled_models"] == ["model-alpha"]
                assert r.json()["registry"]["default_model"] == "model-alpha"
                r = await c.post("/ui/api/models/enabled", headers={
                    "X-CSRF-Token": csrf}, json={
                    "model": "model-alpha", "enabled": True})
                assert r.status_code == 200, r.text
                assert r.json()["disabled_models"] == []
                assert r.json()["default_model"] == "model-alpha"

                # Web UI /ui/api/models/park endpoint
                r = await c.post("/ui/api/models/park", json={
                    "model": "model-alpha"})
                assert r.status_code == 403  # CSRF enforced
                r = await c.post("/ui/api/models/park", headers={
                    "X-CSRF-Token": csrf}, json={"model": ""})
                assert r.status_code == 400

                r = await c.patch("/ui/api/settings", headers={
                    "X-CSRF-Token": csrf}, json={
                    "unavailable_model_policy": "error",
                    "max_body_mb": 64,
                    "proxy_sock_read_s": 240,
                    "proxy_total_s": 1200,
                })
                assert r.status_code == 200
                assert r.json()["unavailable_model_policy"] == "error"
                assert r.json()["proxy"]["sock_read_s"] == 240
                assert r.json()["proxy"]["total_s"] == 1200

                # Below the documented floor is rejected, not silently applied.
                r = await c.patch("/ui/api/settings", headers={
                    "X-CSRF-Token": csrf}, json={
                    "proxy_sock_read_s": 5,
                })
                assert r.status_code == 400
                assert r.json()["error"]["code"] == "invalid_settings"

                r = await c.post("/ui/api/check", headers={
                    "X-CSRF-Token": csrf}, json={})
                assert r.status_code == 200
                assert r.json()["checked"][0]["online"] is True

                # logout clears the session
                r = await c.post("/ui/api/logout", headers={
                    "X-CSRF-Token": csrf}, json={})
                assert r.status_code == 200
                r = await c.get("/ui/api/state")
                assert r.status_code == 401
        finally:
            await ws.stop()
    _run(go())


def test_web_open_mode_session_and_csrf(tmp_path):
    async def go():
        reg = _make_reg(tmp_path, token="", require=False)
        ws = WebServer(_service(reg), port=0)
        await ws.start()
        try:
            async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{ws.port}") as c:
                r = await c.get("/ui/api/session")
                assert r.status_code == 200
                info = r.json()
                assert info["authenticated"] is True
                csrf = info["csrf_token"]
                r = await c.get("/ui/api/state")
                assert r.status_code == 200
                r = await c.post("/ui/api/endpoints", headers={
                    "X-CSRF-Token": csrf}, json={
                    "name": "mockup", "url": "http://127.0.0.1:1/v1"})
                assert r.status_code == 201, r.text
        finally:
            await ws.stop()
    _run(go())


def test_web_token_change_invalidates_existing_sessions(tmp_path):
    async def go():
        reg = _make_reg(tmp_path, token="old-token", require=True)
        ws = WebServer(_service(reg), port=0)
        await ws.start()
        try:
            async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{ws.port}") as c:
                r = await c.post("/ui/api/login", json={"token": "old-token"})
                assert r.status_code == 200
                csrf = r.json()["csrf_token"]
                r = await c.patch("/ui/api/settings", headers={
                    "X-CSRF-Token": csrf}, json={"web_token": "new-token"})
                assert r.status_code == 200
                # Old cookie is now invalid.
                r = await c.get("/ui/api/state")
                assert r.status_code == 401
                r = await c.post("/ui/api/login", json={"token": "old-token"})
                assert r.status_code == 401
                r = await c.post("/ui/api/login", json={"token": "new-token"})
                assert r.status_code == 200
                r = await c.get("/ui/api/state")
                assert r.status_code == 200
        finally:
            await ws.stop()
    _run(go())


def test_web_chat_streams_through_proxy(tmp_path):
    async def go():
        upstream, _ = make_upstream(["model-alpha"], id_tag="webmock",
                                    stream=True)
        async with serve(upstream) as (base, _runner):
            reg = _make_reg(tmp_path, token="", require=False)
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            ep = reg.add("mockup", base + "/v1")
            ep.online = True
            ep.models = ["model-alpha"]
            proxy = Proxy(reg, Stats(), reg.proxy_host, reg.proxy_port)
            await proxy.start()
            service = ControlService(
                reg, Stats(), proxy, _StubChecker(), LogBuffer(),
                asyncio.Event())
            ws = WebServer(service, port=0)
            await ws.start()
            try:
                async with httpx.AsyncClient(
                        base_url=f"http://127.0.0.1:{ws.port}",
                        timeout=20.0) as c:
                    info = (await c.get("/ui/api/session")).json()
                    csrf = info["csrf_token"]
                    chunks = []
                    async with c.stream(
                            "POST", "/ui/api/chat",
                            headers={"X-CSRF-Token": csrf},
                            json={"model": "model-alpha",
                                  "messages": [{"role": "user",
                                                "content": "hi"}],
                                  "stream": True}) as r:
                        assert r.status_code == 200, r.text
                        async for line in r.aiter_lines():
                            if line.startswith("data:"):
                                chunks.append(line)
                    joined = "\n".join(chunks)
                    assert "reply-webmock-model-alpha" in joined
            finally:
                await ws.stop()
                await proxy.stop()
    _run(go())


def test_web_port_range_and_auto_name(tmp_path):
    async def go():
        reg = _make_reg(tmp_path)
        ws = WebServer(_service(reg), port=0)
        await ws.start()
        try:
            async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{ws.port}") as c:
                html = await c.get("/")
                assert "10.10.1.101:8888-8899" in html.text
                js = await c.get("/static/app.js")
                assert "endpointDisplayName" in js.text

                info = (await c.get("/ui/api/session")).json()
                csrf = info["csrf_token"]
                r = await c.post(
                    "/ui/api/endpoints",
                    headers={"X-CSRF-Token": csrf},
                    json={"url": "10.10.1.101:8888-8890", "name": ""})
                assert r.status_code == 201, r.text
                body = r.json()
                assert body["count"] == 3
                assert [ep["base_url"] for ep in body["created"]] == [
                    "http://10.10.1.101:8888/v1",
                    "http://10.10.1.101:8889/v1",
                    "http://10.10.1.101:8890/v1",
                ]
                assert all(ep["auto_name"] is True for ep in body["created"])
                # Before probe, fallback name is host:port; once probed (1 model), it becomes model-alpha.
                assert [ep["name"] for ep in body["created"]] == [
                    "10.10.1.101:8888",
                    "10.10.1.101:8889",
                    "10.10.1.101:8890",
                ]
                chk = await c.post("/ui/api/check", headers={"X-CSRF-Token": csrf})
                assert chk.status_code == 200
                st = (await c.get("/ui/api/state")).json()
                assert all(ep["name"] == "model-alpha" for ep in st["registry"]["endpoints"])

                first_id = body["created"][0]["id"]
                r2 = await c.patch(
                    f"/ui/api/endpoints/{first_id}",
                    headers={"X-CSRF-Token": csrf},
                    json={"name": "pinned-name", "auto_name": False})
                assert r2.status_code == 200
                assert r2.json()["name"] == "pinned-name"
                assert r2.json()["auto_name"] is False
        finally:
            await ws.stop()
    _run(go())


def test_web_context_column_and_model_meta(tmp_path):
    async def go():
        reg = _make_reg(tmp_path)
        ep = reg.add("spark", "http://127.0.0.1:1/v1")
        ep.online = True
        ep.models = ["glm-5"]
        ep.model_meta["glm-5"] = {"max_model_len": 131072}
        ws = WebServer(_service(reg), port=0)
        await ws.start()
        try:
            async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{ws.port}") as c:
                html = await c.get("/")
                assert "<th>Context</th>" in html.text
                js = await c.get("/static/app.js")
                assert "formatContextLength" in js.text
                assert "preserveWorkspaceScroll" in js.text
                assert "rowKey" in js.text
                css = await c.get("/static/styles.css")
                assert "overflow-anchor: none" in css.text
                st = (await c.get("/ui/api/state")).json()
                ep_snap = st["registry"]["endpoints"][0]
                assert ep_snap["runtime"]["model_meta"]["glm-5"]["max_model_len"] == 131072
        finally:
            await ws.stop()
    _run(go())
