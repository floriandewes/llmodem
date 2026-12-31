"""Client for the local llmodem daemon management API.

The TUI (and later the web UI) uses this module instead of mutating the
``Registry`` directly. The daemon is the single writer of ``config.json``.
"""

from __future__ import annotations

import json
from typing import Any, Optional

import httpx

from .endpoints import (DEFAULT_MANAGEMENT_HOST, DEFAULT_MANAGEMENT_PORT,
                        Registry)


class ControlError(RuntimeError):
    def __init__(self, message: str, *, status: Optional[int] = None,
                 code: Optional[str] = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def connect_host(bind: str) -> str:
    """Turn a bind address into a usable client address.

    ``0.0.0.0`` / empty means "all interfaces"; local clients should use
    loopback instead of trying to connect to the catch-all address.
    """
    if bind in ("", "0.0.0.0", "::"):
        return "127.0.0.1"
    return bind


def management_base_url(host: str, port: int) -> str:
    return f"http://{connect_host(host)}:{int(port)}/api/v1"


class ControlClient:
    def __init__(self, host: str = DEFAULT_MANAGEMENT_HOST,
                 port: int = DEFAULT_MANAGEMENT_PORT, token: str = "",
                 timeout: float = 10.0) -> None:
        self.host = host
        self.port = int(port)
        self.token = token or ""
        self.base_url = management_base_url(self.host, self.port)
        self.timeout = timeout
        self._client = httpx.Client(timeout=httpx.Timeout(timeout))

    @classmethod
    def from_registry(cls, reg: Registry, timeout: float = 10.0) -> "ControlClient":
        return cls(reg.management_host, reg.management_port,
                   reg.management_token, timeout=timeout)

    def close(self) -> None:
        self._client.close()

    # ---- low-level request ----
    def _headers(self) -> dict[str, str]:
        return ({"Authorization": f"Bearer {self.token}"}
                if self.token else {})

    def _request(self, method: str, path: str, *,
                 json_body: Optional[dict] = None,
                 params: Optional[dict] = None,
                 timeout: Optional[float] = None) -> Any:
        url = self.base_url + path
        try:
            r = self._client.request(
                method, url, json=json_body, params=params,
                headers=self._headers(),
                timeout=httpx.Timeout(timeout or self.timeout),
            )
        except httpx.RequestError as e:
            raise ControlError(f"daemon unreachable at {url}: {e}") from e
        if r.status_code >= 400:
            try:
                body = r.json()
                err = body.get("error", {}) if isinstance(body, dict) else {}
                message = err.get("message") or r.text[:300]
                code = err.get("code")
            except Exception:  # noqa: BLE001
                message = r.text[:300]
                code = None
            raise ControlError(message, status=r.status_code, code=code)
        if not r.content:
            return None
        try:
            return r.json()
        except json.JSONDecodeError as e:
            raise ControlError(f"invalid JSON from daemon: {e}") from e

    # ---- health / state ----
    def health(self) -> dict:
        return self._request("GET", "/health", timeout=2.0)

    def state(self, *, access_limit: int = 200,
              include_detail: bool = False) -> dict:
        return self._request("GET", "/state", params={
            "access_limit": access_limit,
            "include_detail": "1" if include_detail else "0",
        })

    def access_detail(self, record_id: str) -> dict:
        return self._request("GET", f"/access/{record_id}")

    def logs_since(self, after: int = 0, limit: int = 500) -> dict:
        return self._request("GET", "/logs", params={
            "after": after, "limit": limit})

    # ---- commands ----
    def add_endpoint(self, *, name: str, url: str, api_key: str = "",
                     park_token: str = "", scrape_metrics: bool = True,
                     service: str = "auto",
                     auto_name: Optional[bool] = None) -> dict:
        body: dict[str, Any] = {
            "name": name, "url": url, "api_key": api_key,
            "park_token": park_token, "scrape_metrics": scrape_metrics,
            "service": service,
        }
        if auto_name is not None:
            body["auto_name"] = bool(auto_name)
        return self._request("POST", "/endpoints", json_body=body)

    def update_endpoint(self, ep_id: str, **fields: Any) -> dict:
        return self._request("PATCH", f"/endpoints/{ep_id}", json_body=fields)

    def delete_endpoint(self, ep_id: str) -> None:
        self._request("DELETE", f"/endpoints/{ep_id}")

    def move_endpoint(self, ep_id: str, delta: int) -> dict:
        return self._request("POST", f"/endpoints/{ep_id}/move",
                             json_body={"delta": delta})

    def move_model(self, model: str, delta: int) -> dict:
        return self._request("POST", "/models/move",
                             json_body={"model": model, "delta": delta})

    def set_default_model(self, model: Optional[str]) -> dict:
        # None clears the default. The key is always sent so a missing body
        # cannot be mistaken for a clear.
        return self._request("POST", "/default-model",
                             json_body={"model": (model or "").strip() or None})

    def park_model(self, model: str) -> dict:
        # One shed uses the recipe's 1800s timeout. A busy lock (409/503)
        # returns immediately and is retried 100 times with a 3s pause.
        return self._request(
            "POST", "/models/park", json_body={"model": model},
            timeout=1800 + 100 * 3)

    def set_model_enabled(self, model: str, enabled: bool) -> dict:
        return self._request("POST", "/models/enabled",
                             json_body={"model": model, "enabled": enabled})

    def reset_endpoint_tokens(self, ep_id: str) -> dict:
        return self._request("POST", f"/endpoints/{ep_id}/reset-tokens",
                             json_body={})

    def reset_model_tokens(self, model: str) -> dict:
        return self._request("POST", "/models/reset-tokens",
                             json_body={"model": model})

    def token_stats(self, model: Optional[str] = None) -> dict:
        params = {"model": model} if model else None
        return self._request("GET", "/token-stats", params=params)

    def reset_all_tokens(self) -> dict:
        return self._request("POST", "/token-stats/reset", json_body={})

    def update_settings(self, values: dict) -> dict:
        return self._request("PATCH", "/settings", json_body=values)

    def check_now(self) -> dict:
        # A probe can legitimately wait behind a long prompt pass; keep this
        # above the checker's own generous timeout.
        return self._request("POST", "/check", timeout=330.0)

    def shutdown(self) -> dict:
        return self._request("POST", "/shutdown", timeout=5.0)
