#!/usr/bin/env python3
"""Seed llmodem config.json with your currently-known endpoints."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from llmodem.endpoints import normalize_url  # noqa: E402

SEED = [
    # (name, raw_url, api_key)
    ("spark-sgta", "10.10.1.101:8000", ""),
    ("gold-qwen", "10.10.1.11:8001", ""),
]

cfg_path = Path.home() / "quantenland.ai" / "llmodem" / "config.json"
cfg_path.parent.mkdir(parents=True, exist_ok=True)

if cfg_path.exists():
    print(f"config already exists: {cfg_path} (not overwriting)")
    sys.exit(0)

endpoints = []
for i, (name, raw, key) in enumerate(SEED):
    endpoints.append({
        "id": name,
        "name": name,
        "base_url": normalize_url(raw),
        "api_key": key,
        "enabled": True,
        "order": i,
        "check_interval_s": 30,
        "scrape_metrics": True,
    })

config = {
    "endpoints": endpoints,
    "default_endpoint_id": endpoints[0]["id"],
    "default_model": "deepseek-v4-flash-0731",
    "fallback_policy": "highest",
    "offline_policy": "error",
    "unknown_model_policy": "fallback_notice",
    "proxy": {"host": "127.0.0.1", "port": 8000},
}
cfg_path.write_text(json.dumps(config, indent=2, ensure_ascii=False))
print(f"wrote seed config: {cfg_path}")
