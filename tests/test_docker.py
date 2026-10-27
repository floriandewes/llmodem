"""Docker/deployment prerequisite tests.

These do not require a container runtime; they verify the environment override
precedence and that the Docker assets stay wired to the daemon/healthcheck.
"""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

from llmodem.endpoints import Registry

ROOT = Path(__file__).resolve().parent.parent


def _clear_overrides(monkeypatch):
    for name in (
        "LLMODEM_PROXY_HOST", "LLMODEM_PROXY_PORT",
        "LLMODEM_PROXY_TOKEN", "LLMODEM_PROXY_REQUIRE_TOKEN",
        "LLMODEM_MANAGEMENT_HOST", "LLMODEM_MANAGEMENT_PORT",
        "LLMODEM_MANAGEMENT_TOKEN", "LLMODEM_MANAGEMENT_REQUIRE_TOKEN",
        "LLMODEM_WEB_HOST", "LLMODEM_WEB_PORT",
        "LLMODEM_WEB_TOKEN", "LLMODEM_WEB_REQUIRE_TOKEN",
        "LLMODEM_WEB_SESSION_SECRET", "LLMODEM_WEB_SECURE_COOKIE",
    ):
        monkeypatch.delenv(name, raising=False)


def test_env_overrides_apply_without_config(tmp_path, monkeypatch):
    _clear_overrides(monkeypatch)
    monkeypatch.setenv("LLMODEM_PROXY_HOST", "0.0.0.0")
    monkeypatch.setenv("LLMODEM_PROXY_PORT", "18080")
    monkeypatch.setenv("LLMODEM_MANAGEMENT_HOST", "0.0.0.0")
    monkeypatch.setenv("LLMODEM_MANAGEMENT_PORT", "18765")
    monkeypatch.setenv("LLMODEM_MANAGEMENT_TOKEN", "env-token")
    monkeypatch.setenv("LLMODEM_MANAGEMENT_REQUIRE_TOKEN", "1")
    monkeypatch.setenv("LLMODEM_WEB_HOST", "0.0.0.0")
    monkeypatch.setenv("LLMODEM_WEB_PORT", "18880")
    monkeypatch.setenv("LLMODEM_WEB_TOKEN", "web-token")
    monkeypatch.setenv("LLMODEM_WEB_REQUIRE_TOKEN", "1")

    reg = Registry(path=Path(tmp_path) / "config.json")
    assert reg.proxy_host == "0.0.0.0"
    assert reg.proxy_port == 18080
    assert reg.management_host == "0.0.0.0"
    assert reg.management_port == 18765
    assert reg.management_token == "env-token"
    assert reg.management_token_required is True
    assert reg.web_host == "0.0.0.0"
    assert reg.web_port == 18880
    assert reg.web_token == "web-token"
    assert reg.web_token_required is True


def test_env_overrides_take_precedence_over_config(tmp_path, monkeypatch):
    _clear_overrides(monkeypatch)
    cfg = Path(tmp_path) / "config.json"
    cfg.write_text(json.dumps({
        "proxy": {"host": "127.0.0.1", "port": 8000},
        "management": {"host": "127.0.0.1", "port": 8765,
                       "token": "config-token", "require_token": False},
    }))
    monkeypatch.setenv("LLMODEM_PROXY_HOST", "0.0.0.0")
    monkeypatch.setenv("LLMODEM_PROXY_PORT", "19000")
    monkeypatch.setenv("LLMODEM_MANAGEMENT_HOST", "0.0.0.0")
    monkeypatch.setenv("LLMODEM_MANAGEMENT_PORT", "19600")
    monkeypatch.setenv("LLMODEM_MANAGEMENT_TOKEN", "env-token")
    monkeypatch.setenv("LLMODEM_MANAGEMENT_REQUIRE_TOKEN", "true")
    monkeypatch.setenv("LLMODEM_WEB_HOST", "0.0.0.0")
    monkeypatch.setenv("LLMODEM_WEB_PORT", "19880")
    monkeypatch.setenv("LLMODEM_WEB_TOKEN", "web-token")
    monkeypatch.setenv("LLMODEM_WEB_REQUIRE_TOKEN", "true")

    reg = Registry(path=cfg)
    assert reg.proxy_host == "0.0.0.0"
    assert reg.proxy_port == 19000
    assert reg.management_host == "0.0.0.0"
    assert reg.management_port == 19600
    assert reg.management_token == "env-token"
    assert reg.management_token_required is True
    assert reg.web_host == "0.0.0.0"
    assert reg.web_port == 19880
    assert reg.web_token == "web-token"
    assert reg.web_token_required is True


def test_textual_is_optional_for_daemon_image():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    deps = data["project"]["dependencies"]
    assert not any(d.lower().startswith("textual") for d in deps), deps
    extras = data["project"]["optional-dependencies"]
    assert any(d.lower().startswith("textual") for d in extras["tui"])
    assert any(d.lower().startswith("textual") for d in extras["test"])


def test_docker_assets_are_present_and_wired():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "FROM python:3.12-slim-bookworm" in dockerfile
    assert "LLMODEM_DIR=/data" in dockerfile
    assert "USER 10001:10001" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "ENTRYPOINT [\"llmodem\", \"daemon\"]" in dockerfile
    assert "LLMODEM_WEB_HOST=0.0.0.0" in dockerfile
    assert "EXPOSE 8000 8765 8080" in dockerfile
    assert (ROOT / ".dockerignore").exists()
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "llmodem-data:/data" in compose
    assert "LLMODEM_MANAGEMENT_HOST: 0.0.0.0" in compose
    assert "LLMODEM_WEB_HOST: 0.0.0.0" in compose
    script = ROOT / "scripts" / "docker-smoke.sh"
    assert script.exists()
    assert script.stat().st_mode & 0o111
    assert (ROOT / "docs" / "DOCKER.md").exists()
