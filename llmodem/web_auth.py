"""Session/CSRF helpers for the browser UI.

The browser never sees the management API token. It logs in with the separate
web token and receives a signed, HttpOnly session cookie plus a CSRF token.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Optional

SESSION_COOKIE = "llmodem_web_session"
SESSION_TTL = 12 * 60 * 60  # 12 hours


def token_fingerprint(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    pad = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + pad)


def _sign(body: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), body.encode("ascii"),
                    hashlib.sha256).hexdigest()


def make_session(secret: str, token: str,
                 ttl: int = SESSION_TTL) -> tuple[str, dict]:
    """Create a signed session cookie value and its payload."""
    payload = {
        "iat": int(time.time()),
        "exp": int(time.time()) + int(ttl),
        "csrf": secrets.token_urlsafe(24),
        "tv": token_fingerprint(token),
    }
    body = _b64encode(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_sign(body, secret)}", payload


def verify_session(cookie: Optional[str], secret: str) -> Optional[dict]:
    if not cookie or not secret:
        return None
    try:
        body, signature = cookie.rsplit(".", 1)
    except ValueError:
        return None
    expected = _sign(body, secret)
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        payload = json.loads(_b64decode(body))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(payload, dict):
        return None
    try:
        exp = int(payload.get("exp", 0))
    except (TypeError, ValueError):
        return None
    if exp < int(time.time()):
        return None
    return payload


def session_matches_token(payload: Optional[dict], token: str) -> bool:
    return bool(payload) and hmac.compare_digest(
        str(payload.get("tv", "")), token_fingerprint(token))


def csrf_ok(payload: Optional[dict], header_value: Optional[str]) -> bool:
    if not payload or not header_value:
        return False
    return hmac.compare_digest(str(payload.get("csrf", "")), header_value)


class LoginRateLimiter:
    """Small in-memory per-client login limiter."""

    def __init__(self, max_attempts: int = 10, window_s: float = 60.0) -> None:
        self.max_attempts = max_attempts
        self.window_s = window_s
        self._lock = threading.Lock()
        self._attempts: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            q = self._attempts[key]
            while q and now - q[0] > self.window_s:
                q.popleft()
            if len(q) >= self.max_attempts:
                return False
            q.append(now)
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._attempts.pop(key, None)
