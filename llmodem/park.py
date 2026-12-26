"""Park a model's TensorFold ranks.

GLM ``patches/engine/0017-rank-park.patch`` and DeepSeek
``zig/patches/0069-rank-park.patch`` add the same admin call. ``POST /admin/park``
with ``reload`` false sheds the named ranks (drops that rank's weights) and
leaves the process and the rank link up. It does not delete the model.

Status is ``GET /admin/resident``. There is no ``GET /admin/park`` route.
GLM answers ``{"resident_mask":N,"generating":N,"lock":true|false}``.
DeepSeek's handler answers ``{"resident_mask":N,"lock":true|false}``.
``resident_mask`` 0 means every rank is parked. A non-zero mask means weights
are still resident. The park POST still returns
``{"ok":true,"mask":N,"resident_mask":N,"mem_available":N}``.

Both recipes map ranks as ``0=spark-sgta,1=spark-s0`` and set
``TF_PARK_NODES=spark-sgta,spark-s0``. The body is that node list plus a
holder. The caller sends ``Authorization: Bearer $TF_PARK_TOKEN``. A peer that
is not up is left alone. Status 409 or 503 is retried, up to 100 times, with a
3 second pause. One attempt waits up to 1800 seconds.
"""

from __future__ import annotations

import json
import os
import time
from typing import Callable, Optional

import httpx

# Whole-model shed: every rank the two recipes list in TF_PARK_NODES.
PARK_NODES = ("spark-sgta", "spark-s0")
SPARK_PARK_PORTS = (":8888", ":8889", ":8890", ":8891")
# This process's lock name. The handler releases it before it answers.
PARK_HOLDER = "llmodem"
PARK_ATTEMPTS = 100
PARK_RETRY_S = 3.0
PARK_TIMEOUT_S = 1800.0
# park-peers.sh caps the resident read at 15 seconds.
RESIDENT_TIMEOUT_S = 15.0

PostFn = Callable[[str, bytes, str, float], tuple[Optional[int], str]]
SleepFn = Callable[[float], None]


def is_park_endpoint(ep) -> bool:
    """True when ``ep`` is a Spark rank-park host or has a park token set."""
    if (getattr(ep, "park_token", "") or "").strip():
        return True
    url = getattr(ep, "base_url", "") or ""
    return any(port in url for port in SPARK_PARK_PORTS)


def _mask_is_parked(mask: int) -> bool:
    """True when all active TP ranks in ``resident_mask`` are shed.

    Standard rank-park clears ``resident_mask`` to 0. Some GLM builds
    initialize unused upper bits of the u32 bitmask to 1, leaving
    ``0xfffffffc`` (4294967292) once ranks 0..1 are parked.
    """
    return mask == 0 or ((mask & 0x3) == 0 and (mask & 0xFFFFFFF0) == 0xFFFFFFF0)


def _is_truthy_metric(raw: object) -> Optional[bool]:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    try:
        return float(raw) != 0.0
    except (TypeError, ValueError):
        return bool(raw)


def parse_park_status(data: object) -> Optional[str]:
    """Derive ``'parked'`` or ``'active'`` from status/metrics fields."""
    if not isinstance(data, dict):
        return None
    parked = _is_truthy_metric(data.get("parked"))
    engine_parked = _is_truthy_metric(data.get("engine_parked"))
    if parked is True or engine_parked is True:
        return "parked"
    if data.get("resident_mask") is not None:
        try:
            mask = int(data["resident_mask"])
            return "parked" if _mask_is_parked(mask) else "active"
        except (TypeError, ValueError):
            return None
    if parked is False:
        return "active"
    return None


class ParkError(Exception):
    def __init__(self, message: str, *, status: Optional[int] = None,
                 code: str = "park_failed") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def admin_root(base_url: str) -> str:
    """Server root. Endpoint URLs end in ``/v1``."""
    base = (base_url or "").rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    return base


def admin_park_url(base_url: str) -> str:
    """Server root plus ``/admin/park`` (POST only)."""
    return admin_root(base_url) + "/admin/park"


def admin_resident_url(base_url: str) -> str:
    """Server root plus ``/admin/resident`` (GET status)."""
    return admin_root(base_url) + "/admin/resident"


def park_body(nodes: tuple[str, ...] = PARK_NODES,
              holder: str = PARK_HOLDER) -> bytes:
    """Compact JSON the rank-park scanner accepts.

    It reads quoted strings from the first array and a ``"holder":"..."``
    field. Key order matches the recipe's ``nodesBody``.
    """
    payload = {"nodes": list(nodes), "holder": holder}
    return json.dumps(payload, separators=(",", ":")).encode()


def request_headers(token: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    return headers


def default_post(url: str, body: bytes, token: str,
                 timeout: float) -> tuple[Optional[int], str]:
    """One POST. ``None`` means the peer is not up (transport failure)."""
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout)) as client:
            response = client.post(url, content=body, headers=request_headers(token))
    except httpx.RequestError:
        return None, ""
    return response.status_code, response.text


def _error_message(text: str) -> str:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return ""
    if not isinstance(data, dict):
        return ""
    err = data.get("error")
    if isinstance(err, dict) and err.get("message"):
        return str(err["message"])
    return ""


def _ok_fields(text: str) -> dict:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for key in ("ok", "mask", "resident_mask", "mem_available"):
        if key in data:
            out[key] = data[key]
    return out


def park_admin(url: str, *, token: str, post: PostFn, sleep: SleepFn,
               attempts: int = PARK_ATTEMPTS) -> dict:
    """POST ``/admin/park`` the way ``postPeer`` does in both patches."""
    body = park_body()
    last_status: Optional[int] = None
    last_text = ""
    for attempt in range(1, attempts + 1):
        status, text = post(url, body, token, PARK_TIMEOUT_S)
        if status is None:
            raise ParkError(f"{url} is not up", code="not_up")
        if status == 200:
            return {"status": status, **_ok_fields(text)}
        last_status = status
        last_text = text
        if status in (409, 503) and attempt < attempts:
            sleep(PARK_RETRY_S)
            continue
        break
    if last_status in (409, 503):
        raise ParkError(f"{url} stayed busy", status=last_status,
                        code="park_busy")
    message = _error_message(last_text) or f"park returned {last_status}"
    raise ParkError(message, status=last_status, code="park_failed")


def park_model(registry, model: str, *, token: Optional[str] = None,
               post: Optional[PostFn] = None,
               sleep: Optional[SleepFn] = None) -> dict:
    """Shed the ranks of every enabled endpoint that serves ``model``.

    The registry is not modified: the model stays listed. An endpoint's
    configured ``park_token`` takes precedence over ``TF_PARK_TOKEN`` unless
    an explicit ``token`` override is passed.
    """
    model = (model or "").strip()
    if not model:
        raise ParkError("model is required", status=400, code="invalid_model")
    env_token = os.environ.get("TF_PARK_TOKEN", "")
    if post is None:
        post = default_post
    if sleep is None:
        sleep = time.sleep
    endpoints = registry.find_endpoints_with_model(model)
    if not endpoints:
        raise ParkError(f"no endpoint serves {model}", status=404,
                        code="not_found")
    parked = []
    for ep in endpoints:
        url = admin_park_url(ep.base_url)
        ep_token = token if token is not None else (
            (getattr(ep, "park_token", "") or "").strip() or env_token
        )
        prev_state = getattr(ep, "park_state", None)
        ep.park_state = "parking"
        try:
            detail = park_admin(url, token=ep_token, post=post, sleep=sleep)
        except Exception:
            ep.park_state = None if prev_state == "parking" else prev_state
            raise
        ep.park_state = parse_park_status(detail) or "parked"
        parked.append({"endpoint": ep.name, "url": url, **detail})
    return {"model": model, "parked": parked}
