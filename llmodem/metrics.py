"""Lightweight Prometheus /metrics scraper & comptibility.

We hit both /metrics and /v1/metrics on an endpoint and pull the counters
we care about (vLLM request/token gauges, optional NV GPU chatter from node
exporters that happen to be co-listed). Malformed bodies never raise.
"""

from __future__ import annotations

import re
from typing import Any, Optional

import httpx

_METRIC_LINE = re.compile(r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(?P<labels>[^}]*)\})?\s+(?P<value>[-+0-9.eE]+)")


def _parse_metrics_text(text: str) -> dict[str, float]:
    """Return {metric_name: value} for the LAST occurrence of each metric."""
    out: dict[str, float] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _METRIC_LINE.match(line)
        if not m:
            continue
        try:
            out[m.group("name")] = float(m.group("value"))
        except ValueError:
            continue
    return out


def _extract(parsed: dict[str, float]) -> dict[str, Any]:
    """Pick the interesting counters out of the flat {name: value} map.

    `tokens_total` is the raw *cumulative* counter (a delta over time gives a
    rate). `vllm_num_preemptions_total` is deliberately NOT matched here — it
    is a different counter (preemptions, not generated tokens).
    """
    want: dict[str, Optional[float]] = {
        "tokens_total": None, "queue": None, "running": None,
        "gpu_util": None, "cache_util": None, "swapped": None,
        "resident_mask": None, "parked": None, "engine_parked": None,
    }
    for key, pat in {
        "tokens_total": r"(?i)vllm:iteration_tokens_total|vllm:generation_tokens_total|"
                        r"tensorfold:generation_tokens_total|"
                        r"llamacpp:tokens_predicted_total|"
                        r"llm:.*tokens.*_s|vllm:(.*)tokens.*sum",
        "queue": r"(?i)vllm:num_requests_waiting|vllm_num_requests_waiting|"
                 r"tensorfold:requests_waiting",
        "running": r"(?i)vllm:num_requests_running|vllm_num_requests_running|"
                   r"tensorfold:requests_running|vllm:num_requests_swapped",
        "gpu_util": r"(?i)nv_gpu_utilization|gpu_utilization|DCGM_FI_DEV_GPU_UTIL",
        "cache_util": r"(?i)vllm:gpu_cache_usage_perc|vllm_gpu_cache_usage_perc|"
                      r"tensorfold:kv_cache_usage_ratio",
        "swapped": r"(?i)vllm:num_requests_swapped",
        "resident_mask": r"(?i)^(?:tensorfold[:_])?resident_mask$",
        "parked": r"(?i)^(?:tensorfold[:_])?parked$",
        "engine_parked": r"(?i)^(?:tensorfold[:_])?engine_parked$",
    }.items():
        rx = re.compile(pat)
        matches = {name: v for name, v in parsed.items() if rx.search(name)}
        if matches:
            # pick the first alphabetical (stable) key
            pick = sorted(matches)[0]
            want[key] = matches[pick]
    return {"metrics": want, "raw_count": len(parsed)}


async def scrape_endpoint(base_url: str, api_key: str = "", timeout: float = 8.0,
                          client: Optional[httpx.AsyncClient] = None) -> dict[str, Any]:
    """Try to scrape prometheus metrics from an endpoint. Returns dict or raises.

    `client` may be a long-lived `httpx.AsyncClient` to reuse (the checker's
    single shared client). When omitted, a short-lived client is created for
    this call.
    """
    url = base_url.rstrip("/")
    candidates = [url + "/metrics", url.replace("/v1", "", 1) + "/metrics"]
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    last_err: Optional[Exception] = None
    owned = client is None
    if owned:
        client = httpx.AsyncClient(timeout=timeout)
    try:
        for cand in candidates:
            try:
                r = await client.get(cand, headers=headers)
                if r.status_code == 200:
                    parsed = _parse_metrics_text(r.text)
                    info = _extract(parsed)
                    info["url"] = cand
                    info["ok"] = True
                    return info
                last_err = RuntimeError(f"HTTP {r.status_code}")
            except Exception as e:  # noqa: BLE001
                last_err = e
    finally:
        if owned:
            await client.aclose()
    raise RuntimeError(f"no /metrics at {base_url}: {last_err}")
