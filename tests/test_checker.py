"""Checker + prometheus /metrics parsing tests on ephemeral ports."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from _helpers import make_upstream, serve

from llmodem.endpoints import Registry
from llmodem.checker import Checker
from llmodem import metrics as metrics_mod


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def reg(tmp_path):
    return Registry(path=Path(tmp_path) / "config.json")


def test_check_discovers_models_and_capabilities(tmp_path):
    async def go():
        app, _ = make_upstream(
            ["qwen2.5-vl-7b", "bge-m3", "deepseek-v4-flash-0731"],
            metrics_text=(
                "# TYPE vllm:num_requests_running gauge\n"
                'vllm:num_requests_running{} 3\n'
                'vllm:num_requests_waiting{} 2\n'
                'vllm:iteration_tokens_total{model="x"} 120\n'
                'nv_gpu_utilization{gpu="0"} 87.5\n'))
        reg = Registry(path=Path(tmp_path) / "config.json")
        ep = reg.add("mock", "http://127.0.0.1:1/v1")
        async with serve(app) as (base, _runner):
            ep.base_url = base + "/v1"
            checker = Checker(reg)
            await checker._check(ep)
            assert ep.online is True, ep.last_error
            assert ep.latency_ms is not None
            assert "qwen2.5-vl-7b" in ep.models
            assert "bge-m3" in ep.models
            assert "deepseek-v4-flash-0731" in ep.models
            assert set(ep.capabilities) == {"vision", "embedding"}, ep.capabilities
            await checker.stop()
    _run(go())


def test_metrics_parse_without_preemptions_confusion():
    # tokens_total must come from the token counters, NOT from a
    # vllm_num_preemptions_total counter that happens to match.
    parsed = {
        "vllm:iteration_tokens_total": 500.0,
        "vllm_num_preemptions_total": 999.0,
    }
    info = metrics_mod._extract(parsed)
    assert info["metrics"]["tokens_total"] == 500.0
    # vllm_num_preemptions_total alone must not set tokens_total
    info2 = metrics_mod._extract({"vllm_num_preemptions_total": 999.0})
    assert info2["metrics"]["tokens_total"] is None


def test_tokens_rate_is_delta_over_interval(tmp_path):
    async def go():
        counter = {"value": 100.0}
        app, _ = make_upstream(
            ["m"],
            metrics_text=lambda _req: f"vllm:iteration_tokens_total{{}} {counter['value']:.0f}\n")
        reg = Registry(path=Path(tmp_path) / "config.json")
        ep = reg.add("mock", "http://127.0.0.1:1/v1")
        checker = Checker(reg)
        async with serve(app) as (base, _runner):
            ep.base_url = base + "/v1"
            # first probe: baseline only, no rate
            await checker._check(ep)
            assert (ep.metrics.get("metrics") or {}).get("tokens_total") == 100.0
            assert "tokens_s" not in (ep.metrics.get("metrics") or {})
            # second probe with a larger cumulative counter => real rate
            await asyncio.sleep(0.05)
            counter["value"] = 160.0
            await checker._check(ep)
            m2 = ep.metrics["metrics"]
            assert m2["tokens_total"] == 160.0
            assert m2["tokens_s"] is not None and m2["tokens_s"] > 0
            assert m2["tokens_s"] <= (160.0 - 100.0) / 0.05, m2["tokens_s"]
            await checker.stop()
    _run(go())


def test_check_marks_offline_on_transport_error(tmp_path):
    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        ep = reg.add("dead", "http://127.0.0.1:1/v1")  # port 1 -> connection refused
        checker = Checker(reg)
        await checker._check(ep)
        assert ep.online is False
        assert ep.last_error is not None
        await checker.stop()
    _run(go())


def test_r_probes_via_checker(tmp_path):
    """`r` must call _check, not just reconcile tasks.

    We simulate what action_refresh does: run `_check` on every enabled
    endpoint of the checker and assert the endpoint actually got probed (its
    model list updated from the mock).
    """
    async def go():
        app, _ = make_upstream(["model-from-mock"])
        reg = Registry(path=Path(tmp_path) / "config.json")
        ep = reg.add("mock", "http://127.0.0.1:1/v1")
        async with serve(app) as (base, _runner):
            ep.base_url = base + "/v1"
            ep.online = None  # not probed yet
            checker = Checker(reg)
            for e in [x for x in reg.ordered() if x.enabled]:
                await checker._check(e)
            assert ep.online is True
            assert "model-from-mock" in ep.models
            await checker.stop()
    _run(go())


def test_degraded_endpoint_is_retried_on_short_backoff(tmp_path):
    """A degraded (down/unresolved) endpoint must be re-probed on the short
    degraded backoff, NOT after the full check_interval_s.

    Regression: an endpoint whose probe failed stayed unrecovered for the whole
    `check_interval_s` (30s) unless the user pressed `r`. The loop now retries a
    non-healthy endpoint after `down_retry_s` (default 5s), so it self-recovers
    as soon as the host is reachable again.
    """
    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        ep = reg.add("dead", "http://127.0.0.1:1/v1")
        ep.extra["check_interval_s"] = 30.0  # long interval; must NOT gate retry

        checker = Checker(reg)
        calls: list[float] = []

        async def fake_check(e):  # always reports the endpoint down
            calls.append(time.time())
            e.online = False
            e.last_error = "down"
        checker._check = fake_check  # type: ignore[method-assign]

        task = asyncio.create_task(checker._loop(ep))
        await asyncio.sleep(5.5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        # With interval=30s the OLD loop would probe exactly once here. The
        # degraded backoff (~5s) must give us at least a second probe.
        assert len(calls) >= 2, f"degraded endpoint not retried promptly: {calls}"
        gap = calls[1] - calls[0]
        assert 3.0 <= gap <= 10.0, f"unexpected degraded backoff gap: {gap:.2f}s"
        await checker.stop()
    _run(go())
