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


def test_metrics_recognises_tensorfold_names():
    """The Spark/tensorfold head exposes tensorfold:* gauges, not vllm:* ones.
    Those must feed load-aware routing and the queue display."""
    parsed = {
        "tensorfold:requests_running": 2.0,
        "tensorfold:requests_waiting": 3.0,
        "tensorfold:generation_tokens_total": 4567.0,
        "tensorfold:kv_cache_usage_ratio": 0.75,
    }
    info = metrics_mod._extract(parsed)
    m = info["metrics"]
    assert m["running"] == 2.0
    assert m["queue"] == 3.0
    assert m["tokens_total"] == 4567.0
    assert m["cache_util"] == 0.75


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


def test_check_detects_whisper_audio_capability(tmp_path):
    """A whisper checkpoint must be discovered as an `audio` (STT) model so the
    proxy can route speech-to-text requests to it."""
    async def go():
        app, _ = make_upstream(
            ["whisper-1", "Systran/faster-whisper-large-v3", "chat-model"])
        reg = Registry(path=Path(tmp_path) / "config.json")
        ep = reg.add("mock", "http://127.0.0.1:1/v1")
        async with serve(app) as (base, _runner):
            ep.base_url = base + "/v1"
            checker = Checker(reg)
            await checker._check(ep)
            assert ep.online is True, ep.last_error
            assert ep.capabilities.get("audio") == [
                "whisper-1", "Systran/faster-whisper-large-v3"], ep.capabilities
            assert "chat-model" not in ep.capabilities.get("audio", [])
            await checker.stop()
    _run(go())


# ---- declared service (Fix 2B) --------------------------------------------

def test_check_declared_audio_service_marks_every_model(tmp_path):
    """An endpoint declared as audio gets the audio capability for all its
    models, even when the names give no heuristic hint."""
    async def go():
        app, _ = make_upstream(["llm-small", "creature-big"])
        reg = Registry(path=Path(tmp_path) / "config.json")
        ep = reg.add("whisper", "http://127.0.0.1:1/v1")
        ep.service = "audio"
        async with serve(app) as (base, _runner):
            ep.base_url = base + "/v1"
            checker = Checker(reg)
            await checker._check(ep)
            assert ep.capabilities.get("audio") == ["llm-small", "creature-big"]
            await checker.stop()
    _run(go())


def test_check_declared_chat_service_ignores_whisper_name(tmp_path):
    """An endpoint declared as chat is treated as text even if a model name
    looks like whisper."""
    async def go():
        app, _ = make_upstream(["whisper-1"])
        reg = Registry(path=Path(tmp_path) / "config.json")
        ep = reg.add("chat", "http://127.0.0.1:1/v1")
        ep.service = "chat"
        async with serve(app) as (base, _runner):
            ep.base_url = base + "/v1"
            checker = Checker(reg)
            await checker._check(ep)
            assert ep.capabilities == {}, ep.capabilities
            await checker.stop()
    _run(go())


# ---- soft/hard probe failures (Fix 3A) ------------------------------------

def test_soft_probe_failure_keeps_endpoint_online(tmp_path):
    reg = Registry(path=Path(tmp_path) / "config.json")
    ep = reg.add("busy", "http://127.0.0.1:1/v1")
    ep.online = True
    checker = Checker(reg)
    # one timeout while busy must NOT take it out of service
    checker._probe_failed(ep, "probe timeout (TimeoutException)", soft=True)
    assert ep.online is True, "one soft failure must keep it online"
    assert ep._probe_fail_streak == 1
    # a second consecutive soft failure marks it down
    checker._probe_failed(ep, "probe timeout (TimeoutException)", soft=True)
    assert ep.online is False, "two soft failures mark it down"
    # a hard (connection) error marks it down immediately
    ep.online = True
    ep._probe_fail_streak = 0
    checker._probe_failed(ep, "unreachable (ConnectError)", soft=False)
    assert ep.online is False
    assert ep.last_error.startswith("unreachable")


def test_successful_probe_resets_fail_streak(tmp_path):
    async def go():
        app, _ = make_upstream(["m"])
        reg = Registry(path=Path(tmp_path) / "config.json")
        ep = reg.add("mock", "http://127.0.0.1:1/v1")
        ep.online = False
        ep._probe_fail_streak = 3
        async with serve(app) as (base, _runner):
            ep.base_url = base + "/v1"
            checker = Checker(reg)
            await checker._check(ep)
            assert ep.online is True
            assert ep._probe_fail_streak == 0
            await checker.stop()
    _run(go())


def test_expand_endpoint_urls_and_validation():
    from llmodem.endpoints import expand_endpoint_urls, MAX_PORT_RANGE

    assert expand_endpoint_urls("10.10.1.101:8888") == ["http://10.10.1.101:8888/v1"]
    urls = expand_endpoint_urls("10.10.1.101:8888-8890")
    assert urls == [
        "http://10.10.1.101:8888/v1",
        "http://10.10.1.101:8889/v1",
        "http://10.10.1.101:8890/v1",
    ]
    assert expand_endpoint_urls("https://host.local:9000-9001/custom") == [
        "https://host.local:9000/custom",
        "https://host.local:9001/custom",
    ]
    with pytest.raises(ValueError):
        expand_endpoint_urls("10.10.1.101:8890-8888")
    with pytest.raises(ValueError):
        expand_endpoint_urls("10.10.1.101:0-5")
    with pytest.raises(ValueError):
        expand_endpoint_urls("10.10.1.101:65530-65536")
    with pytest.raises(ValueError):
        expand_endpoint_urls(f"10.10.1.101:1-{MAX_PORT_RANGE + 1}")


def test_check_auto_name_single_and_multi_model(tmp_path):
    async def go():
        cfg = Path(tmp_path) / "config.json"
        models_served = ["Qwen3-Coder"]
        single_app, _ = make_upstream(models_served)
        multi_app, _ = make_upstream(["model-a", "model-b"])
        reg = Registry(path=cfg)
        checker = Checker(reg)

        async with serve(single_app) as (base1, _r1), serve(multi_app) as (base2, _r2):
            ep_auto = reg.add("", base1 + "/v1", auto_name=True)
            ep_manual = reg.add("my-custom", base1 + "/v1", auto_name=False)
            assert ep_auto.auto_name is True
            assert ep_manual.auto_name is False

            await checker._check(ep_auto)
            await checker._check(ep_manual)
            assert ep_auto.name == "Qwen3-Coder"
            assert ep_manual.name == "my-custom"
            assert Registry(path=cfg).get(ep_auto.id).name == "Qwen3-Coder"

            # Moving to a multi-model endpoint reverts auto-probed name to host:port
            # while keeping auto_name=True.
            ep_auto.base_url = base2 + "/v1"
            await checker._check(ep_auto)
            assert ep_auto.auto_name is True
            assert ep_auto.name != "Qwen3-Coder"
            assert ep_auto.name.startswith("127.0.0.1:")
            await checker.stop()
    _run(go())


def test_check_preserves_model_meta_and_llamacpp_props(tmp_path):
    from aiohttp import web
    from llmodem.endpoints import Endpoint, extract_context_length, format_context_length

    async def go():
        app = web.Application()

        async def v1_models(_req):
            return web.json_response({
                "object": "list",
                "data": [
                    {
                        "id": "vllm-model",
                        "object": "model",
                        "owned_by": "vllm",
                        "max_model_len": 131072,
                        "created": 1700000000,
                    },
                    {
                        "id": "llama-model",
                        "object": "model",
                        "owned_by": "llamacpp",
                        "meta": {"n_ctx_train": 262144},
                    },
                ],
            })

        async def props(_req):
            return web.json_response({"default_generation_settings": {"n_ctx": 32768}})

        app.router.add_get("/v1/models", v1_models)
        app.router.add_get("/props", props)

        reg = Registry(path=Path(tmp_path) / "config.json")
        checker = Checker(reg)
        async with serve(app) as (base, _runner):
            ep = reg.add("mixed", base + "/v1")
            await checker._check(ep)
            assert ep.model_meta["vllm-model"]["max_model_len"] == 131072
            assert ep.model_meta["vllm-model"]["created"] == 1700000000
            assert "owned_by" not in ep.model_meta["vllm-model"]
            assert ep.model_meta["llama-model"]["context_length"] == 32768
            assert ep.model_meta["llama-model"]["meta"]["n_ctx"] == 32768
            assert extract_context_length(ep.model_meta["vllm-model"]) == 131072
            assert extract_context_length(ep.model_meta["llama-model"]) == 32768
            assert reg.model_context_length("vllm-model") == 131072
            assert reg.model_context_length("llama-model") == 32768
            assert format_context_length(131072) == "128k"
            assert format_context_length(32768) == "32k"
            assert format_context_length(None) == "—"

            snap = ep.to_snapshot()
            restored = Endpoint.from_snapshot(snap)
            assert restored.model_meta == ep.model_meta
            await checker.stop()
    _run(go())
