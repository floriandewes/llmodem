"""Version consistency tests across packaging, UIs, health endpoints, and docs."""
from __future__ import annotations

import asyncio
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import httpx

from _helpers import free_port

import llmodem
from llmodem.app import LlmodemApp
from llmodem.control_service import ControlService
from llmodem.endpoints import Registry
from llmodem.logbuf import LogBuffer
from llmodem.proxy import Proxy
from llmodem.stats import Stats

ROOT = Path(__file__).resolve().parent.parent


def test_version_matches_everywhere():
    ver = llmodem.__version__
    assert re.fullmatch(r"\d+\.\d+\.\d+", ver), ver

    with (ROOT / "pyproject.toml").open("rb") as f:
        meta = tomllib.load(f)
    assert meta["project"]["version"] == ver
    assert LlmodemApp.TITLE == f"llmodem v{ver}"


def test_no_hardcoded_version_literals_in_source():
    stale_re = re.compile(r"\bv?0\.1\.\d+\b")
    for path in (ROOT / "llmodem").rglob("*"):
        if path.suffix not in {".py", ".js", ".html"}:
            continue
        if path.name == "__init__.py":
            continue
        text = path.read_text(encoding="utf-8")
        assert not stale_re.search(text), f"Hardcoded version literal in {path}"


def test_health_endpoints_and_web_ui_reflect_version(tmp_path):
    ver = llmodem.__version__
    reg = Registry(path=Path(tmp_path) / "config.json")
    reg.proxy_host = "127.0.0.1"
    reg.proxy_port = free_port()
    stats = Stats()
    proxy = Proxy(reg, stats, reg.proxy_host, reg.proxy_port)

    class _NoopChecker:
        def on_endpoints_changed(self):
            pass

    svc = ControlService(reg, stats, proxy, _NoopChecker(), LogBuffer(), asyncio.Event())
    assert svc.health()["version"] == ver

    async def go():
        await proxy.start()
        try:
            async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{reg.proxy_port}") as c:
                r = await c.get("/health")
                assert r.status_code == 200
                assert r.json()["version"] == ver
        finally:
            await proxy.stop()

    asyncio.run(go())

    html = (ROOT / "llmodem" / "webui" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "llmodem" / "webui" / "app.js").read_text(encoding="utf-8")
    assert 'id="app-version"' in html
    assert "setAppVersion" in js
    assert "health.version" in js


def test_agents_doc_and_version_script_exist():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "Every commit must bump the patch" in agents
    assert "scripts/bump_version.py" in agents

    res = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "bump_version.py"), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
