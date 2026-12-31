"""Tests for persistent per-model/per-endpoint token counters, formatting,
resets, time-series statistics, Web BFF routes, and TUI integration."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx
import pytest

from _helpers import free_port, make_upstream, serve

from llmodem.checker import Checker
from llmodem.control_service import ControlService
from llmodem.endpoints import Registry, format_token_count
from llmodem.logbuf import LogBuffer
from llmodem.proxy import Proxy
from llmodem.stats import Stats
from llmodem.web import WebServer


def _run(coro):
    return asyncio.run(coro)


def test_format_token_count_compacts_large_numbers():
    assert format_token_count(None) == "0"
    assert format_token_count(0) == "0"
    assert format_token_count(-5) == "0"
    assert format_token_count(42) == "42"
    assert format_token_count(999) == "999"
    assert format_token_count(1_000) == "1k"
    assert format_token_count(2_000) == "2k"
    assert format_token_count(2_340) == "2.3k"
    assert format_token_count(9_960) == "10k"
    assert format_token_count(12_345) == "12k"
    assert format_token_count(999_499) == "999k"
    assert format_token_count(999_600) == "1M"
    assert format_token_count(6_000_000) == "6M"
    assert format_token_count(6_400_000) == "6.4M"
    assert format_token_count(10_000_000_000) == "10B"
    assert format_token_count(1_500_000_000_000) == "1.5T"


def test_tokens_survive_llmodem_restart_and_endpoint_restart(tmp_path):
    cfg = Path(tmp_path) / "config.json"
    reg = Registry(path=cfg)
    ep = reg.add("spark-glm", "http://127.0.0.1:8888/v1")
    ep.models = ["GLM-5.3-Flash"]

    # First scrape establishes baseline (starts cleanly at 0).
    assert reg.record_metrics_tokens(ep.id, 1000) == 0
    assert ep.tokens_generated == 0
    assert ep.tokens_metric_last == 1000

    # Normal increment of 500 tokens.
    assert reg.record_metrics_tokens(ep.id, 1500) == 500
    assert ep.tokens_generated == 500
    assert reg.model_tokens_generated("GLM-5.3-Flash") == 500

    # Simulate llmodem restart: reload fresh Registry from disk.
    reg2 = Registry(path=cfg)
    ep2 = reg2.get(ep.id)
    assert ep2 is not None
    ep2.models = ["GLM-5.3-Flash"]
    assert ep2.tokens_generated == 500
    assert ep2.tokens_metric_last == 1500
    assert reg2.model_tokens_generated("GLM-5.3-Flash") == 500

    # Tokens generated while llmodem was restarting are captured without double counting.
    assert reg2.record_metrics_tokens(ep2.id, 1800) == 300
    assert ep2.tokens_generated == 800

    # Simulate upstream endpoint restart: Prometheus counter resets to 0 then reaches 120.
    assert reg2.record_metrics_tokens(ep2.id, 120) == 120
    assert ep2.tokens_generated == 920
    assert ep2.tokens_metric_last == 120
    assert reg2.model_tokens_generated("GLM-5.3-Flash") == 920

    # Another llmodem restart still preserves 920 and the new baseline 120.
    reg3 = Registry(path=cfg)
    ep3 = reg3.get(ep.id)
    assert ep3 is not None
    assert ep3.tokens_generated == 920
    assert ep3.tokens_metric_last == 120
    assert reg3.record_metrics_tokens(ep3.id, 120) == 0
    assert ep3.tokens_generated == 920


def test_proxy_and_metrics_reconcile_without_double_counting(tmp_path):
    cfg = Path(tmp_path) / "config.json"
    reg = Registry(path=cfg)
    ep = reg.add("spark-ds", "http://127.0.0.1:8890/v1")
    ep.models = ["DeepSeek-V4.1"]

    # Baseline scrape at 1000.
    reg.record_metrics_tokens(ep.id, 1000)
    assert ep.tokens_generated == 0

    # Proxied completion immediately credits 250 tokens.
    reg.record_proxy_tokens(ep.id, "DeepSeek-V4.1", 250)
    assert ep.tokens_generated == 250
    assert ep.tokens_proxy_pending == 250

    # Next Prometheus scrape sees 1250 (+250) -> reconciled, zero double-count.
    assert reg.record_metrics_tokens(ep.id, 1250) == 0
    assert ep.tokens_generated == 250
    assert ep.tokens_proxy_pending == 0

    # Direct client bypassing proxy generates 100 tokens -> scrape picks up +100.
    assert reg.record_metrics_tokens(ep.id, 1350) == 100
    assert ep.tokens_generated == 350
    assert reg.model_tokens_generated("DeepSeek-V4.1") == 350


def test_proxy_records_tokens_end_to_end_and_persists(tmp_path):
    from aiohttp import web

    async def go():
        app = web.Application()

        async def models_h(_req):
            return web.json_response({"object": "list", "data": [{"id": "llama-local", "object": "model"}]})

        async def chat_h(req):
            body = await req.json()
            return web.json_response({
                "id": "mock",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 75, "total_tokens": 87},
            })

        app.router.add_get("/v1/models", models_h)
        app.router.add_post("/v1/chat/completions", chat_h)

        cfg = Path(tmp_path) / "config.json"
        reg = Registry(path=cfg)
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        async with serve(app) as (base, _runner):
            ep = reg.add("local", base + "/v1")
            ep.online = True
            ep.models = ["llama-local"]
            stats = Stats()
            proxy = Proxy(reg, stats, reg.proxy_host, reg.proxy_port)
            await proxy.start()
            try:
                async with httpx.AsyncClient() as client:
                    r = await client.post(
                        f"http://127.0.0.1:{reg.proxy_port}/v1/chat/completions",
                        json={
                            "model": "llama-local",
                            "messages": [{"role": "user", "content": "hi"}],
                            "stream": False,
                        },
                    )
                    assert r.status_code == 200, r.text
                    assert ep.tokens_generated == 75
                    assert reg.model_tokens_generated("llama-local") == 75
            finally:
                await proxy.stop()

        # Reload after restart: count and history survive.
        reloaded = Registry(path=cfg)
        ep_reloaded = reloaded.get(ep.id)
        assert ep_reloaded is not None
        assert ep_reloaded.tokens_generated == 75
        snap = reloaded.token_stats_snapshot()
        assert snap["totals"]["all_time"] == 75
        assert snap["totals"]["last_1m"] == 75

    _run(go())


def test_only_user_reset_or_endpoint_delete_clears_counter(tmp_path):
    cfg = Path(tmp_path) / "config.json"
    reg = Registry(path=cfg)
    ep1 = reg.add("ep1", "http://127.0.0.1:8888/v1")
    ep2 = reg.add("ep2", "http://127.0.0.1:8890/v1")
    ep1.models = ["model-a"]
    ep2.models = ["model-b"]
    ep1.metrics = {"metrics": {"tokens_total": 5000.0}}

    reg.record_proxy_tokens(ep1.id, "model-a", 1200)
    reg.record_proxy_tokens(ep2.id, "model-b", 3400)
    assert ep1.tokens_generated == 1200
    assert ep2.tokens_generated == 3400

    # User resets ep1: anchored at 5000 so identical scrape keeps it at 0.
    assert reg.reset_endpoint_tokens(ep1.id) is True
    assert ep1.tokens_generated == 0
    assert ep1.tokens_metric_last == 5000
    assert reg.record_metrics_tokens(ep1.id, 5000) == 0
    assert ep1.tokens_generated == 0
    assert ep2.tokens_generated == 3400

    # Deleting ep2 removes its counter & history; re-adding starts at 0.
    assert reg.remove(ep2.id) is True
    snap = reg.token_stats_snapshot()
    assert snap["totals"]["all_time"] == 0
    assert snap["totals"]["last_1m"] == 0
    ep2_new = reg.add("ep2", "http://127.0.0.1:8890/v1")
    assert ep2_new.tokens_generated == 0


def test_token_history_buckets_across_min_hour_day_month(tmp_path):
    cfg = Path(tmp_path) / "config.json"
    reg = Registry(path=cfg)
    ep = reg.add("spark", "http://127.0.0.1:8888/v1")
    ep.models = ["GLM-5.3-Flash"]

    now = 1_760_000_000.0  # fixed deterministic UTC timestamp
    reg.record_proxy_tokens(ep.id, "GLM-5.3-Flash", 100, ts=now)
    reg.record_proxy_tokens(ep.id, "GLM-5.3-Flash", 200, ts=now - 10 * 60)
    reg.record_proxy_tokens(ep.id, "GLM-5.3-Flash", 400, ts=now - 3 * 3600)
    reg.record_proxy_tokens(ep.id, "GLM-5.3-Flash", 800, ts=now - 2 * 86400)
    reg.record_proxy_tokens(ep.id, "GLM-5.3-Flash", 1600, ts=now - 20 * 86400)

    # Reload from disk to verify persistence of token-stats.json.
    reg2 = Registry(path=cfg)
    snap = reg2.token_stats_snapshot(now=now)
    t = snap["totals"]
    assert t["last_1m"] == 100
    assert t["last_1h"] == 300
    assert t["last_24h"] == 700
    assert t["last_7d"] == 1500
    assert t["last_30d"] == 3100
    assert t["all_time"] == 3100
    assert len(snap["series"]["minute"]) == 60
    assert len(snap["series"]["hour"]) == 24
    assert len(snap["series"]["day"]) == 30
    assert len(snap["series"]["month"]) == 12
    assert snap["models"][0]["model"] == "GLM-5.3-Flash"
    assert snap["models"][0]["total"] == 3100


def test_web_ui_tokens_column_stats_page_and_reset_api(tmp_path):
    class _StubProxy:
        def update_limits(self) -> None:
            pass

    class _StubChecker:
        def on_endpoints_changed(self) -> None:
            pass

        async def _check(self, ep) -> None:
            ep.online = True

    async def go():
        cfg = Path(tmp_path) / "config.json"
        reg = Registry(path=cfg)
        reg.web_host = "127.0.0.1"
        reg.web_port = 0
        reg.web_token = "tok"
        reg.web_token_required = True
        ep = reg.add("glm", "http://127.0.0.1:8888/v1")
        ep.online = True
        ep.models = ["GLM-5.3-Flash"]
        reg.record_proxy_tokens(ep.id, "GLM-5.3-Flash", 6_000_000)

        svc = ControlService(
            reg, Stats(), _StubProxy(), _StubChecker(), LogBuffer(),
            asyncio.Event(),
        )
        ws = WebServer(svc, port=0)
        await ws.start()
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{ws.port}"
            ) as c:
                html_resp = await c.get("/")
                html = html_resp.text
                assert html_resp.headers.get("Cache-Control") == "no-cache"
                from llmodem import __version__ as llmodem_ver
                assert f"/static/styles.css?v={llmodem_ver}" in html
                assert f"/static/app.js?v={llmodem_ver}" in html
                assert '<th>Load</th><th class="num">Tokens</th>' in html
                assert 'data-view="stats"' in html
                assert 'id="view-stats"' in html
                assert 'id="stats-models-table"' in html

                js_resp = await c.get("/static/app.js")
                assert js_resp.headers.get("Cache-Control") == "no-cache"
                js = js_resp.text
                assert "formatTokenCount" in js
                assert "renderStatsView" in js

                r = await c.post("/ui/api/login", json={"token": "tok"})
                assert r.status_code == 200
                csrf = r.json()["csrf_token"]

                r = await c.get("/ui/api/token-stats")
                assert r.status_code == 200
                body = r.json()
                assert body["totals"]["all_time"] == 6_000_000
                assert body["models"][0]["model"] == "GLM-5.3-Flash"

                # Reset without CSRF is rejected.
                r = await c.post(f"/ui/api/endpoints/{ep.id}/reset-tokens", json={})
                assert r.status_code == 403

                # Reset with CSRF clears counter & history.
                r = await c.post(
                    f"/ui/api/endpoints/{ep.id}/reset-tokens",
                    headers={"X-CSRF-Token": csrf},
                    json={},
                )
                assert r.status_code == 200
                assert r.json()["tokens_generated"] == 0
                assert reg.get(ep.id).tokens_generated == 0

                # Re-add tokens and reset via model route.
                reg.record_proxy_tokens(ep.id, "GLM-5.3-Flash", 2000)
                r = await c.post(
                    "/ui/api/models/reset-tokens",
                    headers={"X-CSRF-Token": csrf},
                    json={"model": "GLM-5.3-Flash"},
                )
                assert r.status_code == 200
                assert r.json()["tokens_generated"] == 0
                assert reg.model_tokens_generated("GLM-5.3-Flash") == 0
        finally:
            await ws.stop()

    _run(go())


def test_tui_tokens_column_reset_and_stats_modal(tmp_path):
    from llmodem.app import ConfirmModal, LlmodemApp, TokenStatsModal

    async def go():
        cfg = Path(tmp_path) / "config.json"
        reg = Registry(path=cfg)
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        ep = reg.add("spark-glm", "http://127.0.0.1:1/v1")
        ep.online = True
        ep.models = ["GLM-5.3-Flash"]
        reg.record_proxy_tokens(ep.id, "GLM-5.3-Flash", 6_000_000)

        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            et = app.query_one("#endpoints-table")
            et_cols = [
                (c.label.plain if hasattr(c.label, "plain") else str(c.label)).strip()
                for c in et.ordered_columns
            ]
            load_i = et_cols.index("LOAD")
            assert et_cols[load_i + 1] == "TOKENS", et_cols
            et_cells = [
                (c.plain if hasattr(c, "plain") else str(c)).strip()
                for c in et.get_row_at(0)
            ]
            assert et_cells[load_i + 1] == "6M", et_cells

            mt = app.query_one("#models-table")
            mt_cols = [
                (c.label.plain if hasattr(c.label, "plain") else str(c.label)).strip()
                for c in mt.ordered_columns
            ]
            assert "TOKENS" in mt_cols, mt_cols
            tok_i = mt_cols.index("TOKENS")
            mt_cells = [
                (c.plain if hasattr(c, "plain") else str(c)).strip()
                for c in mt.get_row_at(0)
            ]
            assert mt_cells[tok_i] == "6M", mt_cells

            # Press `g` to open TokenStatsModal
            await pilot.press("g")
            await pilot.pause(0.2)
            assert isinstance(app.screen, TokenStatsModal)
            await pilot.press("escape")
            await pilot.pause(0.1)

            # Press `t` in ENDPOINTS window -> confirm with `y` -> resets to 0
            await pilot.press("t")
            await pilot.pause(0.2)
            assert isinstance(app.screen, ConfirmModal)
            await pilot.press("y")
            await pilot.pause(0.2)
            assert ep.tokens_generated == 0
            et_cells2 = [
                (c.plain if hasattr(c, "plain") else str(c)).strip()
                for c in et.get_row_at(0)
            ]
            assert et_cells2[load_i + 1] == "0", et_cells2

    _run(go())
