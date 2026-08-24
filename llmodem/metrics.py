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
    """Pick the interesting counters out of the flat {name: value} map."""
    want: dict[str, Optional[float]] = {
        "tokens_s": None, "queue": None, "running": None,
        "gpu_util": None, "cache_util": None, "swapped": None,
    }
    for key, pat in {
        "tokens_s": r"(?i)vllm:iteration_tokens_total|vllm:generation_tokens_total|"
                   r"vllm_num_preemptions_total|llm:.*tokens.*_s|vllm:(.*)tokens.*sum",
        "queue": r"(?i)vllm:num_requests_waiting|vllm_num_requests_waiting",
        "running": r"(?i)vllm:num_requests_running|vllm_num_requests_running|"
                   r"vllm:num_requests_swapped",
        "gpu_util": r"(?i)nv_gpu_utilization|gpu_utilization|DCGM_FI_DEV_GPU_UTIL",
        "cache_util": r"(?i)vllm:gpu_cache_usage_perc|vllm_gpu_cache_usage_perc",
        "swapped": r"(?i)vllm:num_requests_swapped",
    }.items():
        rx = re.compile(pat)
        matches = {name: v for name, v in parsed.items() if rx.search(name)}
        if matches:
            # pick the first alphabetical (stable) key
            pick = sorted(matches)[0]
            want[key] = matches[pick]
    return {"metrics": want, "raw_count": len(parsed)}


async def scrape_endpoint(base_url: str, api_key: str = "", timeout: float = 8.0) -> dict[str, Any]:
    """Try to scrape prometheus metrics from an endpoint. Returns dict or raises."""
    url = base_url.rstrip("/")
    candidates = [url + "/metrics", url.replace("/v1", "", 1) + "/metrics"]
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    last_err: Optional[Exception] = None
    async with httpx.AsyncClient(timeout=timeout) as client:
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
    raise RuntimeError(f"no /metrics at {base_url}: {last_err}")
