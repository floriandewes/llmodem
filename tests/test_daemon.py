"""Daemon split tests: management API, lifecycle, and remote TUI.

These tests run a real llmodem daemon subprocess on ephemeral ports so the
split between the control UI and the proxy is exercised end-to-end.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from _helpers import free_port, make_upstream, serve

from llmodem.control import ControlClient, ControlError
from llmodem.endpoints import Registry
from llmodem.app import LlmodemApp

ROOT = Path(__file__).resolve().parent.parent


def _wait_health(client: ControlClient, proc: subprocess.Popen,
                 log_path: Path, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("daemon exited:\n" + log_path.read_text(
                errors="replace")[-3000:])
        try:
            return client.health()
        except ControlError:
            time.sleep(0.1)
    raise RuntimeError("daemon did not become healthy:\n" +
                       log_path.read_text(errors="replace")[-3000:])


@contextmanager
def _daemon(tmp_path: Path, *, management_token: str = "",
            management_require_token: bool = False):
    proxy_port = free_port()
    management_port = free_port()
    web_port = free_port()
    while len({proxy_port, management_port, web_port}) != 3:
        management_port = free_port()
        web_port = free_port()
    cfg = {
        "endpoints": [],
        "default_model": None,
        "unavailable_model_policy": "fallback",
        "proxy": {"host": "127.0.0.1", "port": proxy_port},
        "management": {
            "host": "127.0.0.1", "port": management_port,
            "token": management_token,
            "require_token": management_require_token,
        },
        "web": {"host": "127.0.0.1", "port": web_port},
    }
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    log_path = tmp_path / "daemon.log"
    env = os.environ.copy()
    env["LLMODEM_DIR"] = str(tmp_path)
    env["PYTHONUNBUFFERED"] = "1"
    log_file = open(log_path, "ab")
    proc = subprocess.Popen(
        [sys.executable, "-m", "llmodem", "daemon"],
        cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
        stdout=log_file, stderr=subprocess.STDOUT,
        start_new_session=True, close_fds=True)
    log_file.close()
    client = ControlClient("127.0.0.1", management_port,
                           token=management_token, timeout=10.0)
    try:
        health = _wait_health(client, proc, log_path)
        yield proc, client, health, proxy_port, management_port
    finally:
        client.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def test_daemon_health_state_settings_logs_shutdown(tmp_path):
    with _daemon(tmp_path) as (proc, client, health, proxy_port, mgmt_port):
        assert health["status"] == "ok"
        assert health["proxy"]["port"] == proxy_port
        assert health["management"]["port"] == mgmt_port
        assert health["web"]["port"] > 0
        assert (tmp_path / "llmodem-daemon.json").exists()
        pid = json.loads((tmp_path / "llmodem-daemon.json").read_text())
        assert pid["web"]["port"] == health["web"]["port"]

        # The browser UI is served by the daemon and its health is ungated.
        web = health["web"]
        r = httpx.get(f"http://127.0.0.1:{web['port']}/ui/health",
                      timeout=5.0)
        assert r.status_code == 200 and r.json()["status"] == "ok"
        r = httpx.get(f"http://127.0.0.1:{web['port']}/", timeout=5.0)
        assert r.status_code == 200 and "llmodem" in r.text

        state = client.state()
        assert state["registry"]["endpoints"] == []
        assert "stats" in state and "access" in state["stats"]

        snap = client.update_settings({
            "unavailable_model_policy": "error",
            "body_cap_enabled": False,
            "max_body_mb": 64,
            "proxy_sock_read_s": 240,
            "proxy_total_s": 1200,
        })
        assert snap["unavailable_model_policy"] == "error"
        assert snap["proxy"]["body_cap_enabled"] is False
        assert snap["proxy"]["sock_read_s"] == 240
        assert snap["proxy"]["total_s"] == 1200

        logs = client.logs_since(0, 20)
        assert logs["entries"], logs
        assert logs["last_seq"] >= 1

        client.shutdown()
        proc.wait(timeout=10)
        assert proc.returncode == 0
        assert not (tmp_path / "llmodem-daemon.json").exists()


def test_management_token_auth(tmp_path):
    with _daemon(tmp_path, management_token="secret",
                 management_require_token=True) as (proc, client, health,
                                                    proxy_port, mgmt_port):
        # health is intentionally ungated
        assert client.health()["status"] == "ok"
        # state is gated: a client without the token gets 401
        noauth = ControlClient("127.0.0.1", mgmt_port, token="")
        try:
            assert noauth.health()["status"] == "ok"
            with pytest.raises(ControlError) as ei:
                noauth.state()
            assert ei.value.status == 401
        finally:
            noauth.close()
        # correct token works
        tok = ControlClient("127.0.0.1", mgmt_port, token="secret")
        try:
            assert tok.state()["registry"]["endpoints"] == []
        finally:
            tok.close()


def test_daemon_endpoint_crud_probe_and_access(tmp_path):
    # serve() needs a running loop; use a thread-backed loop for the test.
    import threading
    holder = {}
    ready = threading.Event()

    async def serve_forever():
        upstream, _reg = make_upstream(["model-alpha"], id_tag="mockup")
        async with serve(upstream) as (base, runner):
            holder["base"] = base
            holder["runner"] = runner
            ready.set()
            await asyncio.Event().wait()

    loop = asyncio.new_event_loop()

    def loop_thread():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(serve_forever())

    t = threading.Thread(target=loop_thread, daemon=True)
    t.start()
    assert ready.wait(10), "mock upstream did not start"
    base = holder["base"]

    try:
        with _daemon(tmp_path) as (proc, client, health, proxy_port, mgmt_port):
            ep = client.add_endpoint(name="mockup", url=base + "/v1")
            assert ep["name"] == "mockup"
            assert ep["runtime"]["online"] is None

            probe = client.check_now()
            assert probe["checked"][0]["online"] is True
            assert "model-alpha" in probe["checked"][0]["models"]

            state = client.state()
            eps = state["registry"]["endpoints"]
            assert len(eps) == 1
            assert eps[0]["runtime"]["online"] is True
            assert "model-alpha" in eps[0]["runtime"]["models"]

            client.set_default_model("model-alpha")
            state = client.state()
            assert state["registry"]["default_model"] == "model-alpha"

            # Talk to the real proxy listener (not the management API).
            r = httpx.post(
                f"http://127.0.0.1:{proxy_port}/v1/chat/completions",
                json={"model": "model-alpha",
                      "messages": [{"role": "user", "content": "hello"}]},
                timeout=10.0)
            assert r.status_code == 200, r.text
            assert "reply-mockup-model-alpha" in r.json()["choices"][0]["message"]["content"]

            # The access record is visible via the control plane, and detail
            # includes the full prompt/reply.
            for _ in range(50):
                state = client.state()
                access = state["stats"]["access"]
                if access:
                    break
                time.sleep(0.1)
            assert access, "access record never appeared"
            rec = access[-1]
            assert rec["requested_model"] == "model-alpha"
            detail = client.access_detail(rec["id"])
            assert "hello" in detail["prompt"]
            assert "reply-mockup-model-alpha" in detail["reply"]

            # edit / disable / delete
            upd = client.update_endpoint(ep["id"], name="renamed",
                                         enabled=False)
            assert upd["name"] == "renamed" and upd["enabled"] is False
            client.delete_endpoint(ep["id"])
            assert client.state()["registry"]["endpoints"] == []
    finally:
        asyncio.run_coroutine_threadsafe(holder["runner"].cleanup(), loop)
        # Give cleanup a moment; the thread is a daemon and test teardown is
        # not blocked by it.
        time.sleep(0.2)


def test_cli_start_status_stop(tmp_path):
    proxy_port = free_port()
    management_port = free_port()
    web_port = free_port()
    while len({proxy_port, management_port, web_port}) != 3:
        management_port = free_port()
        web_port = free_port()
    (tmp_path / "config.json").write_text(json.dumps({
        "endpoints": [],
        "proxy": {"host": "127.0.0.1", "port": proxy_port},
        "management": {"host": "127.0.0.1", "port": management_port},
        "web": {"host": "127.0.0.1", "port": web_port},
    }))
    env = os.environ.copy()
    env["LLMODEM_DIR"] = str(tmp_path)

    def run(*args):
        return subprocess.run(
            [sys.executable, "-m", "llmodem", *args],
            cwd=str(ROOT), env=env, capture_output=True, text=True,
            timeout=40)

    try:
        start = run("start")
        assert start.returncode == 0, start.stderr
        assert "llmodem daemon running" in start.stdout
        status = run("status")
        assert status.returncode == 0, status.stderr
        assert '"status": "ok"' in status.stdout
    finally:
        stop = run("stop")
        assert stop.returncode == 0, stop.stderr
    assert not (tmp_path / "llmodem-daemon.json").exists()


def test_remote_tui_quit_leaves_daemon_running(tmp_path):
    import threading
    holder = {}
    ready = threading.Event()

    async def serve_forever():
        upstream, _reg = make_upstream(["model-alpha"], id_tag="mockup")
        async with serve(upstream) as (base, runner):
            holder["base"] = base
            holder["runner"] = runner
            ready.set()
            await asyncio.Event().wait()

    loop = asyncio.new_event_loop()

    def loop_thread():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(serve_forever())

    t = threading.Thread(target=loop_thread, daemon=True)
    t.start()
    assert ready.wait(10), "mock upstream did not start"

    try:
        with _daemon(tmp_path) as (proc, client, health, proxy_port, mgmt_port):
            ep = client.add_endpoint(name="mockup", url=holder["base"] + "/v1")
            client.check_now()
            client.set_default_model("model-alpha")

            async def go():
                app = LlmodemApp(client=client)
                async with app.run_test(size=(140, 40)) as pilot:
                    await pilot.pause(0.5)
                    et = app.query_one("#endpoints-table")
                    assert et.row_count == 1, et.row_count
                    mt = app.query_one("#models-table")
                    idx = None
                    for _ in range(50):
                        await pilot.pause(0.2)
                        try:
                            idx = mt.get_row_index("model-alpha")
                            break
                        except Exception:  # noqa: BLE001
                            continue
                    assert idx is not None, "model-alpha never appeared"
                    # r -> daemon probe API
                    await pilot.press("r")
                    await pilot.pause(1.0)
                    assert ep["name"] in [e.name for e in app.reg.ordered()]
                    # quit the TUI
                    await pilot.press("q")
                    await pilot.pause(0.2)
                    # The confirmation must say only the TUI closes.
                    assert "daemon keeps running" in app.screen.message
                    await pilot.press("y")
                    await pilot.pause(0.3)
            asyncio.run(go())

            # The TUI process/loop is gone, but the daemon still answers both
            # the control plane and the proxy data plane.
            fresh = ControlClient("127.0.0.1", mgmt_port, timeout=5.0)
            try:
                assert fresh.health()["status"] == "ok"
                r = httpx.get(
                    f"http://127.0.0.1:{proxy_port}/v1/models", timeout=5.0)
                assert r.status_code == 200
                ids = [m["id"] for m in r.json()["data"]]
                assert "model-alpha" in ids
            finally:
                fresh.close()
    finally:
        asyncio.run_coroutine_threadsafe(holder["runner"].cleanup(), loop)
        time.sleep(0.2)


def test_remote_tui_comma_stops_daemon(tmp_path):
    """`,` quits the TUI and stops the daemon. Declining leaves it running."""
    with _daemon(tmp_path) as (proc, client, _health, proxy_port, mgmt_port):
        async def go():
            app = LlmodemApp(client=client)
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause(0.4)
                await pilot.press("comma")
                await pilot.pause(0.2)
                assert "stop the llmodem daemon" in app.screen.message
                await pilot.press("enter")  # No -> daemon stays up
                await pilot.pause(0.2)
                assert getattr(app, "_exit", False) is False
                assert client.health()["status"] == "ok"
                # q still only detaches. Cancel it so we can stop via comma.
                await pilot.press("q")
                await pilot.pause(0.2)
                assert "daemon keeps running" in app.screen.message
                await pilot.press("escape")
                await pilot.pause(0.2)
                assert client.health()["status"] == "ok"
                await pilot.press("comma")
                await pilot.pause(0.2)
                await pilot.press("y")
                await pilot.pause(0.3)
                assert getattr(app, "_exit", False) is True
        asyncio.run(go())

        proc.wait(timeout=10)
        assert proc.returncode == 0
        assert not (tmp_path / "llmodem-daemon.json").exists()
        fresh = ControlClient("127.0.0.1", mgmt_port, timeout=2.0)
        try:
            with pytest.raises(ControlError):
                fresh.health()
        finally:
            fresh.close()
        with pytest.raises(httpx.HTTPError):
            httpx.get(f"http://127.0.0.1:{proxy_port}/v1/models", timeout=2.0)


def test_management_toggle_model_keeps_config(tmp_path):
    """The control API disables a model without dropping it from config."""
    from llmodem.control_service import ControlService
    from llmodem.logbuf import LogBuffer
    from llmodem.management import ManagementServer
    from llmodem.stats import Stats

    class _Proxy:
        def update_limits(self) -> None:
            return None

    class _Checker:
        def on_endpoints_changed(self) -> None:
            return None

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.management_host = "127.0.0.1"
        reg.management_port = free_port()
        ep = reg.add("mockup", "http://127.0.0.1:1/v1")
        ep.models = ["model-a", "model-b"]
        reg.default_model = "model-a"
        reg.model_order = ["model-a", "model-b"]
        reg.save()
        service = ControlService(
            reg, Stats(), _Proxy(), _Checker(), LogBuffer(), asyncio.Event())
        server = ManagementServer(service)
        await server.start()
        # Async client: a sync ControlClient on this loop would block the
        # server from answering.
        base = f"http://127.0.0.1:{reg.management_port}/api/v1"
        try:
            async with httpx.AsyncClient(base_url=base, timeout=5.0) as c:
                r = await c.post("/models/enabled", json={
                    "model": "model-a", "enabled": False})
                assert r.status_code == 200, r.text
                out = r.json()
                assert out["enabled"] is False
                assert out["ordered_models"] == ["model-a", "model-b"]
                assert out["model_order"] == ["model-a", "model-b"]
                assert out["default_model"] == "model-a"
                snap = (await c.get("/state")).json()["registry"]
                assert snap["disabled_models"] == ["model-a"]
                assert snap["default_model"] == "model-a"
                assert snap["model_order"] == ["model-a", "model-b"]
                assert snap["endpoints"][0]["name"] == "mockup"
                assert snap["endpoints"][0]["runtime"]["models"] == [
                    "model-a", "model-b"]
                r = await c.post("/models/enabled", json={
                    "model": "model-a", "enabled": True})
                assert r.status_code == 200, r.text
                again = (await c.get("/state")).json()["registry"]
                assert again["disabled_models"] == []
                assert again["default_model"] == "model-a"
                assert again["model_order"] == ["model-a", "model-b"]
                r = await c.post("/default-model", json={"model": None})
                assert r.status_code == 200, r.text
                assert r.json()["default_model"] is None
                cleared = (await c.get("/state")).json()["registry"]
                assert cleared["default_model"] is None
                assert cleared["model_order"] == ["model-a", "model-b"]
                r = await c.post("/default-model", json={})
                assert r.status_code == 400
                r = await c.post("/default-model", json={"model": "model-b"})
                assert r.status_code == 200
                assert r.json()["default_model"] == "model-b"
        finally:
            await server.stop()

    asyncio.run(go())
