"""Configuration handling and endpoint registry with URL normalization."""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import threading
import uuid
from pathlib import Path
from typing import Any, Optional

from .token_history import TokenHistory

# Where runtime state (config.json) lives. No absolute path is baked in, so a
# fresh clone of the repo works from anywhere on disk: by default the config
# dir is the project root (the directory containing the `llmodem/` package).
# Set $LLMODEM_DIR to relocate it (e.g. to a shared or system location).
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = Path(os.environ.get("LLMODEM_DIR", _PROJECT_ROOT))
CONFIG_PATH = APP_DIR / "config.json"

DEFAULT_PROXY_HOST = "0.0.0.0"  # bind all interfaces: reachable from outside
DEFAULT_PROXY_PORT = 8000
DEFAULT_CHECK_INTERVAL = 30  # seconds
DEFAULT_PARK_CHECK_INTERVAL = 3.0  # seconds: frequent active/parked state refresh

# Upstream stall handling. A queued request behind a long cold prefill can be
# byte-silent for minutes while the engine works through the prompt pass. The
# old hard-coded 120 s `sock_read` abort made llmodem look flaky and triggered
# a silent downgrade to another model. Keep the default well above the patience
# of long-lived agent clients, and never allow the configured value below the
# old 120 s floor. `total_s` is the whole-request cap; keep it generous enough
# for reasoning streams, and configurable alongside the read timeout.
DEFAULT_PROXY_SOCK_READ_S = 600.0
MIN_PROXY_SOCK_READ_S = 120.0
DEFAULT_PROXY_TOTAL_S = 1800.0
MIN_PROXY_TOTAL_S = 120.0

# Local management/control API used by the TUI (and later the web UI). It is
# loopback-only by default because it can mutate config and read access logs.
# In Docker it can be bound to 0.0.0.0 and protected with a bearer token.
DEFAULT_MANAGEMENT_HOST = "127.0.0.1"
DEFAULT_MANAGEMENT_PORT = 8765

# Browser UI listener. It is separate from the management API so the browser
# can use a session/CSRF-protected BFF while the management API stays internal.
DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8080

# Cap on one proxied request body. aiohttp defaults to 1 MiB, far too small
# for audio transcription uploads (a 25 MB episode is routine), so raise it.
# Both the on/off switch and the size are tunable from Settings -> Audio and
# persisted under `proxy.*` in config.json. `0` bytes means no cap.
DEFAULT_MAX_BODY_MB = 512.0
DEFAULT_BODY_CAP_ENABLED = True

# Audio (whisper) jobs can be heavy on a single GPU, so default to running one
# at a time; the checker would otherwise see a busy worker time out and (before
# debouncing) mark the endpoint down. Tunable from Settings -> Audio.
DEFAULT_MAX_CONCURRENT_AUDIO = 1

# What to do when the requested model is not available on any online endpoint
# (unadvertised, every host serving it down, or all online attempts failed).
# "error" | "fallback"
UNAVAILABLE_MODEL_POLICIES = ("error", "fallback")
DEFAULT_UNAVAILABLE_MODEL_POLICY = "fallback"

# The literal model name a client can send to reach the configured default
# model ("this default model is accessible via the 'default' model").
DEFAULT_MODEL_ALIAS = "default"

# Explicit per-endpoint service declaration (`Endpoint.service`). "auto" keeps
# the name-based heuristic; the others pin every model a host serves to that
# service's capability set, so oddly-named checkpoints (e.g. "large-v3-turbo")
# still route to the right service.
ENDPOINT_SERVICES = ("auto", "chat", "audio", "embedding", "image")
DEFAULT_ENDPOINT_SERVICE = "auto"
SERVICE_CAPABILITIES: dict[str, set[str]] = {
    "chat": set(),          # text service: no non-text capability
    "audio": {"audio"},
    "embedding": {"embedding"},
    "image": {"image"},
}

MODEL_META_RESERVED_KEYS = frozenset({"id", "object", "owned_by", "endpoints"})
_CTX_TOP_KEYS = (
    "max_model_len",
    "n_ctx",
    "context_length",
    "max_context_length",
    "context_window",
    "max_seq_len",
)
_CTX_NESTED_KEYS = ("n_ctx", "context_length", "max_model_len", "n_ctx_train")


def _positive_int(val: Any) -> Optional[int]:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        n = int(val)
        return n if n > 0 else None
    return None


def extract_context_length(meta: Optional[dict[str, Any]]) -> Optional[int]:
    """Return a positive context length from an upstream /v1/models entry."""
    if not isinstance(meta, dict):
        return None
    for k in _CTX_TOP_KEYS:
        n = _positive_int(meta.get(k))
        if n is not None:
            return n
    nested = meta.get("meta")
    if isinstance(nested, dict):
        for k in _CTX_NESTED_KEYS:
            n = _positive_int(nested.get(k))
            if n is not None:
                return n
    return None


def format_context_length(n: Optional[int]) -> str:
    """Format a token context limit concisely (e.g. 32768 -> '32k', 128000 -> '128k')."""
    if n is None or n <= 0:
        return "—"
    if n >= 1024 and n % 1024 == 0:
        return f"{n // 1024}k"
    if n >= 1000 and n % 1000 == 0:
        return f"{n // 1000}k"
    return str(n)


def format_token_count(n: Optional[int]) -> str:
    """Format a generated token count compactly (e.g. 2k, 6M, 10B)."""
    if n is None or isinstance(n, bool):
        return "0"
    try:
        val = float(n)
    except (TypeError, ValueError):
        return "0"
    if val <= 0:
        return "0"
    if val < 1000.0:
        return str(int(val))
    units = ("", "k", "M", "B", "T", "P")
    idx = 0
    while val >= 1000.0 and idx < len(units) - 1:
        val /= 1000.0
        idx += 1
    if val < 10.0:
        rounded = round(val, 1)
        if rounded >= 10.0:
            return f"{int(rounded)}{units[idx]}"
        s = f"{rounded:.1f}"
        if s.endswith(".0"):
            s = s[:-2]
        return f"{s}{units[idx]}"
    rounded_int = int(round(val))
    if rounded_int >= 1000 and idx < len(units) - 1:
        return f"1{units[idx + 1]}"
    return f"{rounded_int}{units[idx]}"


def _coerce_nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return n if n >= 0 else default


def _coerce_optional_nonneg_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def _coerce_token_map(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in value.items():
        if not isinstance(k, str) or not k:
            continue
        n = _coerce_nonneg_int(v, -1)
        if n > 0:
            out[k] = n
    return out


def get_host_ip() -> str:
    """Return a non-loopback IPv4 of this host (the externally reachable one).

    Used so the TUI can publish the *real* address to connect to even though
    the proxy binds the catch-all ``0.0.0.0``. The UDP-connect trick picks the
    address of the default route without sending any packets; it falls back to
    resolving the hostname, then to loopback if nothing is reachable.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))  # no packet is actually sent
        ip = s.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        s.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ip = str(info[4][0])
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return "127.0.0.1"


def _coerce_choice(value: Any, allowed: tuple[str, ...], default: str) -> str:
    if isinstance(value, str) and value in allowed:
        return value
    return default


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return bool(value)


def _coerce_name_list(value: Any) -> list[str]:
    """Unique non-empty strings, in the order they first appear."""
    if not isinstance(value, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if isinstance(item, str) and item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _env_bool(name: str) -> Optional[bool]:
    """Parse an optional boolean environment override.

    Accepts 1/true/yes/on as true and 0/false/no/off as false; any other
    non-empty value is treated as true. Returns None when unset.
    """
    raw = os.environ.get(name)
    if raw is None:
        return None
    value = raw.strip().lower()
    if value in ("0", "false", "no", "off", ""):
        return False
    return True


def _env_int(name: str) -> Optional[int]:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _env_float(name: str) -> Optional[float]:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _coerce_seconds(value: Any, default: float, minimum: float) -> float:
    """Coerce a timeout value, clamping it to the documented floor."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return default
    return max(seconds, minimum)

# Heuristic markers that suggest a model has associated capabilities.
_VISION_HINTS = re.compile(
    r"(?i)(\bvl\b|-vl\b|-vl-|vision|visual|llava|\.5?vl|qwen.*vl|internvl|minicpm-v|"
    r"gemini.*vision|gpt-4[ot].*vision|moondream|pixtral|llama-3\.2.*vision)"
)
_EMBEDDING_HINTS = re.compile(
    r"(?i)(embedding|embed|bge|e5-|text-embedding|instructor|gte-)"
)
_IMAGE_HINTS = re.compile(r"(?i)(tri?gg?er|flux|sdxl|stable-diffusion|mixtral-.*img|image-gen|imagen)")
_AUDIO_HINTS = re.compile(
    r"(?i)(whisper|tts|asr|stt|speech|audio|large-v[0-9])"
)


MAX_PORT_RANGE = 256


def _parse_url_parts(raw: str) -> tuple[str, str, str]:
    s = (raw or "").strip().rstrip("/")
    if not s:
        raise ValueError("empty endpoint")
    if "://" not in s:
        s = "http://" + s
    m = re.match(r"^(https?)://([^/]+)(/.*)?$", s, re.I)
    if not m:
        raise ValueError(f"unrecognized endpoint format: {raw!r}")
    scheme, hostport, path = m.groups()
    suffix = path.rstrip("/") if (path and path != "/") else "/v1"
    return scheme, hostport, suffix


def expand_endpoint_urls(raw: str) -> list[str]:
    """Normalize a single URL or expand a ``host:start-end`` port range."""
    scheme, hostport, suffix = _parse_url_parts(raw)
    rm = re.match(r"^([^\s/:]+):(\d+)-(\d+)$", hostport)
    if rm:
        host, start_s, end_s = rm.groups()
        start, end = int(start_s), int(end_s)
        if not (1 <= start <= 65535 and 1 <= end <= 65535):
            raise ValueError(f"port must be between 1 and 65535: {raw!r}")
        if start > end:
            raise ValueError(f"port range start must be <= end: {raw!r}")
        if end - start + 1 > MAX_PORT_RANGE:
            raise ValueError(f"port range too large (max {MAX_PORT_RANGE}): {raw!r}")
        return [f"{scheme}://{host}:{port}{suffix}" for port in range(start, end + 1)]
    return [normalize_url(raw)]


def normalize_url(raw: str) -> str:
    """Normalize a user-entered endpoint into http(s)://host[:port]/v1 form.

    Examples:
        "192.168.1.10:8000"       -> "http://192.168.1.10:8000/v1"
        "192.168.1.10:8000/"      -> "http://192.168.1.10:8000/v1"
        "http://192.168.1.10:8000/v1" -> unchanged
        "https://x.ai/v1"         -> unchanged
    """
    scheme, hostport, suffix = _parse_url_parts(raw)
    # hostport must have a host (and optional :port)
    hm = re.match(r"^([^\s/:]+)(?::(\d+))?$", hostport)
    if not hm:
        raise ValueError(f"bad host/port in: {raw!r}")
    host, port = hm.groups()
    if port is not None and not (1 <= int(port) <= 65535):
        raise ValueError(f"port must be between 1 and 65535: {raw!r}")
    netloc = f"{host}:{port}" if port else host
    return f"{scheme}://{netloc}{suffix}"


def suggest_name(raw: str) -> str:
    """Propose an endpoint name from its host *and* port.

    Examples:
        "192.168.1.10:8000"  -> "192.168.1.10:8000"
        "http://10.0.0.5/v1" -> "10.0.0.5"

    The port is included whenever the URL specifies one, so two servers on the
    same host but different ports get distinct names. Raises the same
    ``ValueError`` as :func:`normalize_url` for an unparseable input.
    """
    norm = normalize_url(raw)
    # netloc is the host[:port] portion between the scheme and the first "/".
    return norm.split("//", 1)[1].split("/", 1)[0]


def prepare_endpoint_specs(
    raw_url: str,
    raw_name: str = "",
    *,
    auto_name: Optional[bool] = None,
) -> tuple[list[tuple[str, str]], bool]:
    """Expand a URL or port range into ``[(name, normalized_url), ...]``."""
    urls = expand_endpoint_urls(raw_url)
    name = (raw_name or "").strip()
    if auto_name is None:
        auto_name = (not name) or (len(urls) == 1 and name == suggest_name(urls[0]))
    else:
        auto_name = bool(auto_name)
    if len(urls) == 1:
        return [(name or suggest_name(urls[0]), urls[0])], auto_name
    specs: list[tuple[str, str]] = []
    for url in urls:
        netloc = suggest_name(url)
        if name and not auto_name:
            port = netloc.rsplit(":", 1)[1]
            specs.append((f"{name}-{port}", url))
        else:
            specs.append((netloc, url))
    return specs, auto_name


def apply_endpoint_update(ep: "Endpoint", data: dict[str, Any]) -> None:
    """Validate and apply partial endpoint updates consistently."""
    url_changed = False
    if "url" in data:
        ep.base_url = normalize_url(str(data["url"]))
        url_changed = True
    if "base_url" in data:
        ep.base_url = normalize_url(str(data["base_url"]))
        url_changed = True
    has_auto = "auto_name" in data and data["auto_name"] is not None
    if has_auto:
        ep.auto_name = bool(data["auto_name"])
    if "name" in data:
        name = str(data["name"] or "").strip()
        if not name:
            ep.auto_name = True
            ep.name = suggest_name(ep.base_url)
            ep.sync_auto_name()
        elif name != ep.name:
            ep.name = name
            if not has_auto:
                ep.auto_name = False
    if (url_changed or (has_auto and ep.auto_name)) and ep.auto_name:
        ep.sync_auto_name()
    if "api_key" in data:
        ep.api_key = str(data["api_key"] or "")
    if "park_token" in data:
        ep.park_token = str(data["park_token"] or "").strip()
    if "enabled" in data:
        ep.enabled = bool(data["enabled"])
    if "service" in data:
        service = str(data["service"] or "auto")
        if service not in ENDPOINT_SERVICES:
            raise ValueError(f"invalid service: {service!r}")
        ep.service = service
    if "scrape_metrics" in data:
        ep.extra["scrape_metrics"] = bool(data["scrape_metrics"])


def detect_capabilities(model_id: str) -> set[str]:
    """Heuristic capability guess from model name. Conservative."""
    caps: set[str] = set()
    if _VISION_HINTS.search(model_id):
        caps.add("vision")
    if _EMBEDDING_HINTS.search(model_id):
        caps.add("embedding")
    if _IMAGE_HINTS.search(model_id):
        caps.add("image")
    if _AUDIO_HINTS.search(model_id):
        caps.add("audio")
    return caps


class Endpoint:
    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        api_key: str = "",
        park_token: str = "",
        enabled: bool = True,
        endpoint_id: Optional[str] = None,
        order: int = 0,
        service: str = DEFAULT_ENDPOINT_SERVICE,
        auto_name: Optional[bool] = None,
        tokens_generated: int = 0,
        tokens_metric_last: Optional[int] = None,
        tokens_proxy_pending: int = 0,
        model_tokens: Optional[dict[str, int]] = None,
        **extra: Any,
    ) -> None:
        self.id = endpoint_id or uuid.uuid4().hex[:12]
        self.base_url = normalize_url(base_url)
        raw_name = (name or "").strip()
        fallback = suggest_name(self.base_url)
        self.name = raw_name or fallback
        if auto_name is None:
            # Legacy configs with default host:port names opt into auto-naming.
            self.auto_name = (not raw_name) or (raw_name == fallback)
        else:
            self.auto_name = bool(auto_name)
        self.api_key = api_key
        self.park_token = park_token
        self.enabled = enabled
        self.order = order
        # Explicit service declaration: "auto" uses the name heuristic, the
        # others pin the endpoint to that service (see SERVICE_CAPABILITIES).
        self.service = (service if service in ENDPOINT_SERVICES
                        else DEFAULT_ENDPOINT_SERVICE)
        # Persisted cumulative generated token counters. Survive both endpoint
        # and llmodem restarts; only cleared by user reset or endpoint delete.
        self.tokens_generated: int = _coerce_nonneg_int(tokens_generated, 0)
        self.tokens_metric_last: Optional[int] = _coerce_optional_nonneg_int(
            tokens_metric_last)
        self.tokens_proxy_pending: int = _coerce_nonneg_int(
            tokens_proxy_pending, 0)
        self.model_tokens: dict[str, int] = _coerce_token_map(model_tokens)
        self.extra: dict[str, Any] = extra
        # runtime state (not persisted directly)
        self.online: Optional[bool] = None
        self.latency_ms: Optional[float] = None
        self.last_error: Optional[str] = None
        self.last_checked: Optional[float] = None
        self.models: list[str] = []
        self.model_meta: dict[str, dict[str, Any]] = {}
        self.capabilities: dict[str, list[str]] = {}   # capability -> model ids
        self.metrics: dict[str, Any] = {}
        self.metrics_error: Optional[str] = None
        # Runtime park status: None (unknown), "active", "parking", "parked", "loading".
        # Filled by the resident poll (GET /admin/resident), not by GET /admin/park.
        self.park_state: Optional[str] = None
        # Runtime token-counter state for deriving a tokens/s rate from
        # cumulative vLLM counters across check intervals. Not persisted.
        self._tokens_prev_total: Optional[float] = None
        self._tokens_prev_ts: Optional[float] = None
        # Consecutive *soft* probe failures (e.g. a /models timeout while the
        # worker is busy). Runtime-only; keeps a busy endpoint online.
        self._probe_fail_streak = 0

    @property
    def client_base(self) -> str:
        return self.base_url

    def to_dict(self) -> dict[str, Any]:
        d = {
            "id": self.id,
            "name": self.name,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "park_token": self.park_token,
            "enabled": self.enabled,
            "order": self.order,
            "service": self.service,
            "auto_name": self.auto_name,
            "check_interval_s": self.extra.get("check_interval_s", DEFAULT_CHECK_INTERVAL),
            "scrape_metrics": self.extra.get("scrape_metrics", True),
            "tokens_generated": int(self.tokens_generated),
            "tokens_metric_last": self.tokens_metric_last,
            "tokens_proxy_pending": int(self.tokens_proxy_pending),
            "model_tokens": dict(self.model_tokens),
        }
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Endpoint":
        return cls(
            name=d.get("name", "unnamed"),
            base_url=d.get("base_url", ""),
            api_key=d.get("api_key", ""),
            park_token=str(d.get("park_token", "") or ""),
            enabled=d.get("enabled", True),
            endpoint_id=d.get("id"),
            order=d.get("order", 0),
            service=d.get("service", DEFAULT_ENDPOINT_SERVICE),
            auto_name=d.get("auto_name"),
            tokens_generated=d.get("tokens_generated", 0),
            tokens_metric_last=d.get("tokens_metric_last"),
            tokens_proxy_pending=d.get("tokens_proxy_pending", 0),
            model_tokens=d.get("model_tokens"),
            check_interval_s=d.get("check_interval_s", DEFAULT_CHECK_INTERVAL),
            scrape_metrics=d.get("scrape_metrics", True),
        )

    def sync_auto_name(self) -> bool:
        """Update ``self.name`` from discovered models when ``auto_name`` is on."""
        if not self.auto_name:
            return False
        desired = (self.models[0] if len(self.models) == 1
                   else suggest_name(self.base_url))
        if self.name != desired:
            self.name = desired
            return True
        return False

    def to_snapshot(self) -> dict[str, Any]:
        """Persisted config + live runtime state for the control plane."""
        d = self.to_dict()
        d["runtime"] = {
            "online": self.online,
            "latency_ms": self.latency_ms,
            "last_error": self.last_error,
            "last_checked": self.last_checked,
            "models": list(self.models),
            "model_meta": {k: dict(v) for k, v in self.model_meta.items()},
            "capabilities": {k: list(v) for k, v in self.capabilities.items()},
            "metrics": dict(self.metrics),
            "metrics_error": self.metrics_error,
            "park_state": self.park_state,
        }
        return d

    def apply_runtime(self, runtime: Optional[dict[str, Any]]) -> None:
        """Restore live probe state from a daemon snapshot (TUI view)."""
        runtime = runtime or {}
        self.online = runtime.get("online")
        self.latency_ms = runtime.get("latency_ms")
        self.last_error = runtime.get("last_error")
        self.last_checked = runtime.get("last_checked")
        models = runtime.get("models")
        self.models = [m for m in models if isinstance(m, str)] if isinstance(models, list) else []
        model_meta = runtime.get("model_meta")
        self.model_meta = ({
            str(k): dict(v)
            for k, v in model_meta.items() if isinstance(v, dict)
        } if isinstance(model_meta, dict) else {})
        caps = runtime.get("capabilities")
        self.capabilities = ({
            str(k): [m for m in v if isinstance(m, str)]
            for k, v in caps.items() if isinstance(v, list)
        } if isinstance(caps, dict) else {})
        metrics = runtime.get("metrics")
        self.metrics = dict(metrics) if isinstance(metrics, dict) else {}
        self.metrics_error = runtime.get("metrics_error")
        ps = runtime.get("park_state")
        self.park_state = (ps if ps in ("active", "parking", "parked", "loading")
                           else None)

    @classmethod
    def from_snapshot(cls, d: dict[str, Any]) -> "Endpoint":
        ep = cls.from_dict(d)
        ep.apply_runtime(d.get("runtime"))
        return ep

    def __repr__(self) -> str:
        return f"<Endpoint {self.name} {self.base_url} online={self.online}>"


def _aggregate_park_states(eps: list["Endpoint"]) -> Optional[str]:
    """Combine per-endpoint park states into one models-window label."""
    if not eps:
        return None
    states = [getattr(ep, "park_state", None) for ep in eps]
    parked_n = sum(1 for s in states if s in ("parked", "loading"))
    if parked_n == len(eps):
        return "parked"
    if parked_n > 0:
        return f"parked ({parked_n}/{len(eps)})"
    return "active"


class Registry:
    """Owning store for endpoints. Thread-safe-ish (callers hold _lock)."""

    def __init__(self, path: Path = CONFIG_PATH, *, autoload: bool = True) -> None:
        self._path = path
        self._lock = threading.RLock()
        self.endpoints: list[Endpoint] = []
        self.default_model: Optional[str] = None
        self.unavailable_model_policy = DEFAULT_UNAVAILABLE_MODEL_POLICY
        self.model_order: list[str] = []
        # Models the user turned off from the MODELS window. They stay listed
        # and keep their order / default flag; routing skips them until
        # toggled back on.
        self.disabled_models: list[str] = []
        self.proxy_host = DEFAULT_PROXY_HOST
        self.proxy_port = DEFAULT_PROXY_PORT
        # Optional access token for the local proxy listener, plus the switch
        # that decides whether it is enforced. When `proxy_token_required` is
        # True, clients must present the token (Authorization: Bearer <token>)
        # to use /v1; when False the listener is open even if a token is stored.
        self.proxy_token: str = ""
        self.proxy_token_required: bool = False
        # Body-size cap + audio concurrency (Settings -> Audio tab).
        self.body_cap_enabled: bool = DEFAULT_BODY_CAP_ENABLED
        self.max_body_mb: float = DEFAULT_MAX_BODY_MB
        self.max_concurrent_audio: int = DEFAULT_MAX_CONCURRENT_AUDIO
        # Upstream read/total timeouts (seconds). A stall timeout must not be
        # shorter than the patience of the clients llmodem serves.
        self.proxy_sock_read_s: float = DEFAULT_PROXY_SOCK_READ_S
        self.proxy_total_s: float = DEFAULT_PROXY_TOTAL_S
        # Local management/control API (TUI -> daemon, web UI later).
        self.management_host: str = DEFAULT_MANAGEMENT_HOST
        self.management_port: int = DEFAULT_MANAGEMENT_PORT
        self.management_token: str = ""
        self.management_token_required: bool = False
        # Browser UI listener + auth/session settings.
        self.web_host: str = DEFAULT_WEB_HOST
        self.web_port: int = DEFAULT_WEB_PORT
        self.web_token: str = ""
        self.web_token_required: bool = False
        self.web_session_secret: str = ""
        self.web_secure_cookie: bool = False
        self.token_history: TokenHistory = TokenHistory(
            self._path.parent / "token-stats.json", autoload=autoload)
        if autoload:
            self.load()

    # ---- persistence ----
    def load(self) -> None:
        with self._lock:
            if self._path.exists():
                try:
                    data = json.loads(self._path.read_text())
                except Exception as e:
                    print(f"[llmodem] config parse error: {e}")
                else:
                    self._apply_config(data)
            # Environment overrides are applied last so container deployments
            # can set bind/port/token values without editing a mounted config.
            # They also apply when no config file exists yet.
            self._apply_env_overrides()

    def _apply_config(self, data: dict[str, Any]) -> None:
        """Populate settings from a config-shaped dict (load/snapshot)."""
        self.endpoints = [Endpoint.from_dict(e) for e in data.get("endpoints", [])]
        self.endpoints.sort(key=lambda e: e.order)
        self.default_model = data.get("default_model")
        self.unavailable_model_policy = _coerce_choice(
            data.get("unavailable_model_policy"), UNAVAILABLE_MODEL_POLICIES,
            DEFAULT_UNAVAILABLE_MODEL_POLICY)
        self.model_order = [m for m in data.get("model_order", [])
                            if isinstance(m, str)]
        self.disabled_models = _coerce_name_list(data.get("disabled_models"))
        proxy = data.get("proxy", {}) or {}
        self.proxy_host = proxy.get("host", DEFAULT_PROXY_HOST)
        try:
            self.proxy_port = int(proxy.get("port", DEFAULT_PROXY_PORT))
        except (TypeError, ValueError):
            self.proxy_port = DEFAULT_PROXY_PORT
        token = proxy.get("token", "")
        self.proxy_token = token if isinstance(token, str) else ""
        # Legacy configs had no switch: a configured token implied
        # enforcement, so default to that when the key is absent.
        req = proxy.get("require_token")
        self.proxy_token_required = (
            bool(req) if req is not None else bool(self.proxy_token))
        # Body-size cap + audio concurrency (Settings -> Audio tab). Invalid
        # values fall back to the defaults rather than crashing startup.
        self.body_cap_enabled = _coerce_bool(
            proxy.get("body_cap_enabled"), DEFAULT_BODY_CAP_ENABLED)
        try:
            self.max_body_mb = float(
                proxy.get("max_body_mb", DEFAULT_MAX_BODY_MB))
        except (TypeError, ValueError):
            self.max_body_mb = DEFAULT_MAX_BODY_MB
        try:
            self.max_concurrent_audio = max(
                1, int(proxy.get("max_concurrent_audio",
                                 DEFAULT_MAX_CONCURRENT_AUDIO)))
        except (TypeError, ValueError):
            self.max_concurrent_audio = DEFAULT_MAX_CONCURRENT_AUDIO
        self.proxy_sock_read_s = _coerce_seconds(
            proxy.get("sock_read_s"), DEFAULT_PROXY_SOCK_READ_S,
            MIN_PROXY_SOCK_READ_S)
        self.proxy_total_s = _coerce_seconds(
            proxy.get("total_s"), DEFAULT_PROXY_TOTAL_S, MIN_PROXY_TOTAL_S)
        mgmt = data.get("management", {}) or {}
        self.management_host = mgmt.get("host", DEFAULT_MANAGEMENT_HOST)
        try:
            self.management_port = int(mgmt.get("port", DEFAULT_MANAGEMENT_PORT))
        except (TypeError, ValueError):
            self.management_port = DEFAULT_MANAGEMENT_PORT
        mtok = mgmt.get("token", "")
        self.management_token = mtok if isinstance(mtok, str) else ""
        mreq = mgmt.get("require_token")
        self.management_token_required = (
            bool(mreq) if mreq is not None else bool(self.management_token))
        web = data.get("web", {}) or {}
        self.web_host = web.get("host", DEFAULT_WEB_HOST)
        try:
            self.web_port = int(web.get("port", DEFAULT_WEB_PORT))
        except (TypeError, ValueError):
            self.web_port = DEFAULT_WEB_PORT
        wtok = web.get("token", "")
        self.web_token = wtok if isinstance(wtok, str) else ""
        wreq = web.get("require_token")
        self.web_token_required = (
            bool(wreq) if wreq is not None else bool(self.web_token))
        wsec = web.get("session_secret", "")
        self.web_session_secret = wsec if isinstance(wsec, str) else ""
        self.web_secure_cookie = _coerce_bool(
            web.get("secure_cookie"), False)

    def _apply_env_overrides(self) -> None:
        """Apply LLMODEM_* environment overrides (Docker/deployments).

        Precedence: environment > config.json > built-in defaults. Values are
        applied to the in-memory settings; a later save() persists them, which
        is intentional so the effective configuration is visible.
        """
        env = os.environ
        host = env.get("LLMODEM_PROXY_HOST")
        if host is not None:
            self.proxy_host = host
        port = _env_int("LLMODEM_PROXY_PORT")
        if port is not None:
            self.proxy_port = port
        token = env.get("LLMODEM_PROXY_TOKEN")
        if token is not None:
            self.proxy_token = token
        req = _env_bool("LLMODEM_PROXY_REQUIRE_TOKEN")
        if req is not None:
            self.proxy_token_required = req
        sock_read = _env_float("LLMODEM_PROXY_SOCK_READ_S")
        if sock_read is not None:
            self.proxy_sock_read_s = max(sock_read, MIN_PROXY_SOCK_READ_S)
        total = _env_float("LLMODEM_PROXY_TOTAL_S")
        if total is not None:
            self.proxy_total_s = max(total, MIN_PROXY_TOTAL_S)

        mhost = env.get("LLMODEM_MANAGEMENT_HOST")
        if mhost is not None:
            self.management_host = mhost
        mport = _env_int("LLMODEM_MANAGEMENT_PORT")
        if mport is not None:
            self.management_port = mport
        mtoken = env.get("LLMODEM_MANAGEMENT_TOKEN")
        if mtoken is not None:
            self.management_token = mtoken
        mreq = _env_bool("LLMODEM_MANAGEMENT_REQUIRE_TOKEN")
        if mreq is not None:
            self.management_token_required = mreq

        whost = env.get("LLMODEM_WEB_HOST")
        if whost is not None:
            self.web_host = whost
        wport = _env_int("LLMODEM_WEB_PORT")
        if wport is not None:
            self.web_port = wport
        wtoken = env.get("LLMODEM_WEB_TOKEN")
        if wtoken is not None:
            self.web_token = wtoken
        wreq = _env_bool("LLMODEM_WEB_REQUIRE_TOKEN")
        if wreq is not None:
            self.web_token_required = wreq
        wsecret = env.get("LLMODEM_WEB_SESSION_SECRET")
        if wsecret is not None:
            self.web_session_secret = wsecret
        wsecure = _env_bool("LLMODEM_WEB_SECURE_COOKIE")
        if wsecure is not None:
            self.web_secure_cookie = wsecure

    def save(self) -> None:
        with self._lock:
            data = {
                "endpoints": [e.to_dict() for e in self.endpoints],
                "default_model": self.default_model,
                "unavailable_model_policy": self.unavailable_model_policy,
                "model_order": list(self.model_order),
                "disabled_models": list(self.disabled_models),
                "proxy": {"host": self.proxy_host, "port": self.proxy_port,
                          "token": self.proxy_token,
                          "require_token": self.proxy_token_required,
                          "body_cap_enabled": self.body_cap_enabled,
                          "max_body_mb": self.max_body_mb,
                          "max_concurrent_audio": self.max_concurrent_audio,
                          "sock_read_s": self.proxy_sock_read_s,
                          "total_s": self.proxy_total_s},
                "management": {"host": self.management_host,
                               "port": self.management_port,
                               "token": self.management_token,
                               "require_token": self.management_token_required},
                "web": {"host": self.web_host,
                        "port": self.web_port,
                        "token": self.web_token,
                        "require_token": self.web_token_required,
                        "session_secret": self.web_session_secret,
                        "secure_cookie": self.web_secure_cookie},
            }
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # Write atomically (tmp + os.replace) so a crash mid-save can never
            # truncate config.json, then tighten permissions since API keys are
            # stored in plaintext.
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
            os.replace(tmp, self._path)
            try:
                os.chmod(self._path, 0o600)
            except OSError:  # pragma: no cover - non-POSIX / exotic fs
                pass
            self._reindex_orders()

    def _reindex_orders(self) -> None:
        # self.endpoints is always kept in priority order (see load/add/move),
        # so order == list position. Assigning by position here — NOT by
        # re-sorting on stale order values — is what makes move() effective.
        for i, e in enumerate(self.endpoints):
            e.order = i

    # ---- control-plane snapshots ----
    def snapshot(self) -> dict[str, Any]:
        """Full daemon state for the TUI/web control plane."""
        with self._lock:
            return {
                "endpoints": [e.to_snapshot() for e in self.ordered()],
                "default_model": self.default_model,
                "unavailable_model_policy": self.unavailable_model_policy,
                "model_order": list(self.model_order),
                "disabled_models": list(self.disabled_models),
                "proxy": {"host": self.proxy_host, "port": self.proxy_port,
                          "token": self.proxy_token,
                          "require_token": self.proxy_token_required,
                          "body_cap_enabled": self.body_cap_enabled,
                          "max_body_mb": self.max_body_mb,
                          "max_concurrent_audio": self.max_concurrent_audio,
                          "sock_read_s": self.proxy_sock_read_s,
                          "total_s": self.proxy_total_s},
                "management": {"host": self.management_host,
                               "port": self.management_port,
                               "token": self.management_token,
                               "require_token": self.management_token_required},
                "web": {"host": self.web_host,
                        "port": self.web_port,
                        "token": self.web_token,
                        "require_token": self.web_token_required,
                        "session_secret": self.web_session_secret,
                        "secure_cookie": self.web_secure_cookie},
            }

    def apply_snapshot(self, data: dict[str, Any]) -> None:
        """Replace this Registry's in-memory view with a daemon snapshot.

        Does **not** write config: the daemon is the single writer. Used by the
        TUI's remote backend to render live state.
        """
        with self._lock:
            self.endpoints = [Endpoint.from_snapshot(e)
                              for e in data.get("endpoints", [])]
            self.endpoints.sort(key=lambda e: e.order)
            self.default_model = data.get("default_model")
            self.unavailable_model_policy = _coerce_choice(
                data.get("unavailable_model_policy"),
                UNAVAILABLE_MODEL_POLICIES,
                DEFAULT_UNAVAILABLE_MODEL_POLICY)
            self.model_order = [m for m in data.get("model_order", [])
                                if isinstance(m, str)]
            self.disabled_models = _coerce_name_list(data.get("disabled_models"))
            proxy = data.get("proxy", {}) or {}
            self.proxy_host = proxy.get("host", DEFAULT_PROXY_HOST)
            try:
                self.proxy_port = int(proxy.get("port", DEFAULT_PROXY_PORT))
            except (TypeError, ValueError):
                self.proxy_port = DEFAULT_PROXY_PORT
            token = proxy.get("token", "")
            self.proxy_token = token if isinstance(token, str) else ""
            req = proxy.get("require_token")
            self.proxy_token_required = (
                bool(req) if req is not None else bool(self.proxy_token))
            self.body_cap_enabled = _coerce_bool(
                proxy.get("body_cap_enabled"), DEFAULT_BODY_CAP_ENABLED)
            try:
                self.max_body_mb = float(
                    proxy.get("max_body_mb", DEFAULT_MAX_BODY_MB))
            except (TypeError, ValueError):
                self.max_body_mb = DEFAULT_MAX_BODY_MB
            try:
                self.max_concurrent_audio = max(
                    1, int(proxy.get("max_concurrent_audio",
                                     DEFAULT_MAX_CONCURRENT_AUDIO)))
            except (TypeError, ValueError):
                self.max_concurrent_audio = DEFAULT_MAX_CONCURRENT_AUDIO
            self.proxy_sock_read_s = _coerce_seconds(
                proxy.get("sock_read_s"), DEFAULT_PROXY_SOCK_READ_S,
                MIN_PROXY_SOCK_READ_S)
            self.proxy_total_s = _coerce_seconds(
                proxy.get("total_s"), DEFAULT_PROXY_TOTAL_S,
                MIN_PROXY_TOTAL_S)
            mgmt = data.get("management", {}) or {}
            self.management_host = mgmt.get("host", DEFAULT_MANAGEMENT_HOST)
            try:
                self.management_port = int(
                    mgmt.get("port", DEFAULT_MANAGEMENT_PORT))
            except (TypeError, ValueError):
                self.management_port = DEFAULT_MANAGEMENT_PORT
            mtok = mgmt.get("token", "")
            self.management_token = mtok if isinstance(mtok, str) else ""
            mreq = mgmt.get("require_token")
            self.management_token_required = (
                bool(mreq) if mreq is not None else bool(self.management_token))
            web = data.get("web", {}) or {}
            self.web_host = web.get("host", DEFAULT_WEB_HOST)
            try:
                self.web_port = int(web.get("port", DEFAULT_WEB_PORT))
            except (TypeError, ValueError):
                self.web_port = DEFAULT_WEB_PORT
            wtok = web.get("token", "")
            self.web_token = wtok if isinstance(wtok, str) else ""
            wreq = web.get("require_token")
            self.web_token_required = (
                bool(wreq) if wreq is not None else bool(self.web_token))
            wsec = web.get("session_secret", "")
            self.web_session_secret = wsec if isinstance(wsec, str) else ""
            self.web_secure_cookie = _coerce_bool(
                web.get("secure_cookie"), False)

    def ensure_web_session_secret(self) -> str:
        """Return a persistent session-signing secret, generating one if needed."""
        with self._lock:
            if not self.web_session_secret:
                self.web_session_secret = secrets.token_urlsafe(32)
                try:
                    self.save()
                except OSError:  # pragma: no cover - read-only deployments
                    pass
            return self.web_session_secret

    @classmethod
    def from_snapshot(cls, data: dict[str, Any],
                      path: Optional[Path] = None) -> "Registry":
        reg = cls(path=path or CONFIG_PATH, autoload=False)
        reg.apply_snapshot(data)
        return reg

    # ---- CRUD ----
    def add(self, name: str, base_url: str, api_key: str = "",
            park_token: str = "",
            auto_name: Optional[bool] = None) -> Endpoint:
        ep = Endpoint(name=name, base_url=base_url, api_key=api_key,
                      park_token=park_token, auto_name=auto_name,
                      order=len(self.endpoints))
        with self._lock:
            self.endpoints.append(ep)
            self._reindex_orders()
            self.save()
        return ep

    def add_many(
        self,
        specs: list[tuple[str, str]],
        *,
        api_key: str = "",
        park_token: str = "",
        scrape_metrics: bool = True,
        service: str = DEFAULT_ENDPOINT_SERVICE,
        auto_name: Optional[bool] = None,
    ) -> list[Endpoint]:
        """Add multiple ``(name, base_url)`` endpoints in one atomic save."""
        created: list[Endpoint] = []
        with self._lock:
            for name, base_url in specs:
                ep = Endpoint(
                    name=name, base_url=base_url, api_key=api_key,
                    park_token=park_token, service=service,
                    auto_name=auto_name, order=len(self.endpoints),
                    scrape_metrics=bool(scrape_metrics),
                )
                self.endpoints.append(ep)
                created.append(ep)
            self._reindex_orders()
            self.save()
        return created

    def remove(self, ep_id: str) -> bool:
        with self._lock:
            before = len(self.endpoints)
            self.endpoints = [e for e in self.endpoints if e.id != ep_id]
            self._reindex_orders()
            self.save()
            removed = len(self.endpoints) != before
        if removed:
            self.token_history.reset_endpoint(ep_id)
        return removed

    # ---- persistent token counters ----
    def model_tokens_generated(self, model: str) -> int:
        """Total persisted generated tokens attributed to ``model``."""
        if not model:
            return 0
        total = 0
        with self._lock:
            for ep in self.endpoints:
                m_val = ep.model_tokens.get(model, 0)
                if len(ep.models) == 1 and ep.models[0] == model:
                    total += max(m_val, ep.tokens_generated)
                else:
                    total += m_val
        return total

    def record_proxy_tokens(
        self,
        ep_id: str,
        model: str,
        tokens_out: int,
        *,
        ts: Optional[float] = None,
    ) -> int:
        """Add generated tokens observed on a finished proxied request."""
        delta = _coerce_nonneg_int(tokens_out, 0)
        if delta <= 0 or not ep_id:
            return 0
        with self._lock:
            ep = self.get(ep_id)
            if ep is None:
                return 0
            ep.tokens_generated += delta
            m_key = (model or "").strip() or (
                ep.models[0] if len(ep.models) == 1 else ""
            )
            if m_key:
                ep.model_tokens[m_key] = ep.model_tokens.get(m_key, 0) + delta
            if ep.tokens_metric_last is not None:
                ep.tokens_proxy_pending += delta
            self.save()
        self.token_history.record(ep_id, m_key, delta, ts=ts)
        return delta

    def record_metrics_tokens(
        self,
        ep_id: str,
        raw_total: Any,
        *,
        ts: Optional[float] = None,
    ) -> int:
        """Reconcile a scraped cumulative Prometheus counter into persistent totals.

        Survives both endpoint restarts (counter drops -> add all post-restart
        tokens) and llmodem restarts (persisted ``tokens_metric_last`` resumes
        deltas without double-counting).
        """
        if raw_total is None or isinstance(raw_total, bool):
            return 0
        try:
            total = int(float(raw_total))
        except (TypeError, ValueError):
            return 0
        if total < 0 or not ep_id:
            return 0
        recorded_model = ""
        extra = 0
        with self._lock:
            ep = self.get(ep_id)
            if ep is None:
                return 0
            prev_last = ep.tokens_metric_last
            if prev_last is None:
                # First scrape for this endpoint: establish baseline so
                # newly added / deleted-and-readded endpoints start at 0.
                ep.tokens_metric_last = total
                ep.tokens_proxy_pending = 0
                self.save()
                return 0
            if total >= prev_last:
                delta = total - prev_last
            else:
                # Upstream endpoint restarted and its counter reset to 0.
                delta = total
            ep.tokens_metric_last = total
            credited = max(0, ep.tokens_proxy_pending)
            extra = max(0, delta - credited)
            new_pending = max(0, credited - delta)
            ep.tokens_proxy_pending = new_pending
            if extra > 0:
                ep.tokens_generated += extra
                recorded_model = ep.models[0] if len(ep.models) == 1 else ""
                if recorded_model:
                    ep.model_tokens[recorded_model] = (
                        ep.model_tokens.get(recorded_model, 0) + extra
                    )
            if prev_last != total or extra > 0 or new_pending != credited:
                self.save()
        if extra > 0:
            self.token_history.record(ep_id, recorded_model, extra, ts=ts)
        return extra

    @staticmethod
    def _anchor_metric_last(ep: Endpoint) -> None:
        raw = (ep.metrics.get("metrics") or {}).get("tokens_total")
        if raw is None or isinstance(raw, bool):
            return
        try:
            val = int(float(raw))
        except (TypeError, ValueError):
            return
        if val >= 0:
            ep.tokens_metric_last = val

    def reset_endpoint_tokens(self, ep_id: str) -> bool:
        """Reset one endpoint's persisted token counter to zero."""
        with self._lock:
            ep = self.get(ep_id)
            if ep is None:
                return False
            ep.tokens_generated = 0
            ep.model_tokens = {}
            ep.tokens_proxy_pending = 0
            self._anchor_metric_last(ep)
            self.save()
        self.token_history.reset_endpoint(ep_id)
        return True

    def reset_model_tokens(self, model: str) -> bool:
        """Reset persisted generated token counter(s) for ``model``."""
        model = (model or "").strip()
        if not model:
            return False
        single_ids: set[str] = set()
        with self._lock:
            for ep in self.endpoints:
                if len(ep.models) == 1 and ep.models[0] == model:
                    single_ids.add(ep.id)
                    ep.tokens_generated = 0
                    ep.model_tokens = {}
                    ep.tokens_proxy_pending = 0
                    self._anchor_metric_last(ep)
                elif model in ep.model_tokens:
                    removed = ep.model_tokens.pop(model, 0)
                    ep.tokens_generated = max(0, ep.tokens_generated - removed)
            self.save()
        self.token_history.reset_model(model, single_model_ep_ids=single_ids)
        return True

    def reset_all_tokens(self) -> None:
        """Reset persisted generated token counters across all endpoints."""
        with self._lock:
            for ep in self.endpoints:
                ep.tokens_generated = 0
                ep.model_tokens = {}
                ep.tokens_proxy_pending = 0
                self._anchor_metric_last(ep)
            self.save()
        self.token_history.reset_all()

    def token_stats_snapshot(
        self,
        *,
        now: Optional[float] = None,
        model: Optional[str] = None,
    ) -> dict[str, Any]:
        """Return bucketed token statistics (min/hour/day/month + per model)."""
        return self.token_history.snapshot(self, now=now, model=model)

    def rename(self, ep_id: str, new_name: str) -> None:
        with self._lock:
            for e in self.endpoints:
                if e.id == ep_id:
                    e.name = new_name.strip() or e.name
            self.save()

    def set_enabled(self, ep_id: str, enabled: bool) -> None:
        with self._lock:
            for e in self.endpoints:
                if e.id == ep_id:
                    e.enabled = enabled
            self.save()

    def move(self, ep_id: str, delta: int) -> None:
        """Move endpoint up (-1) or down (+1) in ordering."""
        with self._lock:
            idx = next((i for i, e in enumerate(self.endpoints) if e.id == ep_id), None)
            if idx is None:
                return
            ni = idx + delta
            if ni < 0 or ni >= len(self.endpoints):
                return
            self.endpoints[idx], self.endpoints[ni] = self.endpoints[ni], self.endpoints[idx]
            self._reindex_orders()
            self.save()

    def move_model(self, model: str, delta: int) -> None:
        """Move a model up (-1) or down (+1) in the user model order.

        Operates on the full current display order (`ordered_models`, which
        includes models not yet explicitly ordered) and persists the resulting
        whole order, so a move always swaps with a real neighbour even when the
        user has not touched every model.
        """
        with self._lock:
            ordered = self.ordered_models()
            if model not in ordered:
                return
            idx = ordered.index(model)
            ni = idx + delta
            if ni < 0 or ni >= len(ordered):
                # No room to move, but still commit the current order so the
                # model is registered (a first press on an unordered model).
                self.model_order = list(ordered)
                self.save()
                return
            ordered[idx], ordered[ni] = ordered[ni], ordered[idx]
            self.model_order = list(ordered)
            self.save()

    def model_disabled(self, model: str) -> bool:
        return bool(model) and model in self.disabled_models

    def model_park_state(self, model: str) -> Optional[str]:
        """Aggregate online/parked/active/offline state for ``model``."""
        return self.model_window_state(model)

    def model_window_state(self, model: str) -> Optional[str]:
        """State shown in the models window.

        A listed model is active (or parked) when an endpoint serving it is up,
        and offline when no such endpoint is up. A model the user disabled
        stays disabled either way.
        """
        if self.model_disabled(model):
            return "disabled"
        eps = self.find_endpoints_with_model(model)
        if not eps:
            return None
        online = [ep for ep in eps if ep.online is True]
        if not online:
            return "offline"
        return _aggregate_park_states(online) or "active"

    def set_model_enabled(self, model: str, enabled: bool) -> None:
        """Turn a model on or off without removing it.

        The model stays in `model_order`, keeps a default-model mark, and
        remains on every endpoint that advertises it. Only `disabled_models`
        changes, so the opposite call puts it back in service.
        """
        model = (model or "").strip()
        if not model:
            return
        with self._lock:
            if enabled:
                updated = [m for m in self.disabled_models if m != model]
            else:
                updated = list(self.disabled_models)
                if model not in updated:
                    updated.append(model)
            if updated == self.disabled_models:
                return
            self.disabled_models = updated
            self.save()

    def get(self, ep_id: str) -> Optional[Endpoint]:
        with self._lock:
            return next((e for e in self.endpoints if e.id == ep_id), None)

    def get_by_name(self, name: str) -> Optional[Endpoint]:
        with self._lock:
            return next((e for e in self.endpoints if e.name == name), None)

    def ordered(self) -> list[Endpoint]:
        with self._lock:
            return sorted(self.endpoints, key=lambda e: e.order)

    def enabled_ordered(self) -> list[Endpoint]:
        return [e for e in self.ordered() if e.enabled]

    def online_enabled_ordered(self) -> list[Endpoint]:
        """Enabled endpoints whose last probe succeeded. Down / checking are omitted."""
        return [e for e in self.enabled_ordered() if e.online is True]

    def has_model(self, ep: Endpoint, model: str) -> bool:
        return model in ep.models

    def find_endpoints_with_model(self, model: str) -> list[Endpoint]:
        return [e for e in self.enabled_ordered() if self.has_model(e, model)]

    def find_online_endpoints_with_model(self, model: str) -> list[Endpoint]:
        # A disabled model stays advertised and listed. It is not a routing
        # candidate until the user enables it again.
        if self.model_disabled(model):
            return []
        return [e for e in self.online_enabled_ordered() if self.has_model(e, model)]

    @property
    def max_body_bytes(self) -> int:
        """Effective request-body cap in bytes; 0 means no cap at all.

        aiohttp skips its body-size check when this is falsy, so switching the
        cap off in Settings -> Audio truly disables it.
        """
        if not self.body_cap_enabled:
            return 0
        try:
            mb = float(self.max_body_mb)
        except (TypeError, ValueError):
            mb = DEFAULT_MAX_BODY_MB
        return int(max(mb, 0.0) * 1024 * 1024)

    def model_capabilities(self, model: str, *,
                           online_only: bool = True) -> set[str]:
        """Union of detected capabilities for `model` across endpoints.

        A model id is sniffed the same way everywhere, so the result is stable
        regardless of how many hosts serve it. `online_only=True` (the default,
        used by routing) ignores models reachable only on a down host; the TUI
        passes False so the service label survives a temporary outage.
        """
        eps = (self.find_online_endpoints_with_model(model) if online_only
               else self.find_endpoints_with_model(model))
        caps: set[str] = set()
        for e in eps:
            for cap, models in e.capabilities.items():
                if model in models:
                    caps.add(cap)
        return caps

    def model_context_length(self, model: str) -> Optional[int]:
        """First reported context length for ``model``, preferring online endpoints."""
        online = self.find_online_endpoints_with_model(model)
        candidates = online or self.find_endpoints_with_model(model)
        for e in candidates:
            n = extract_context_length(e.model_meta.get(model))
            if n is not None:
                return n
        return None

    def all_models(self) -> dict[str, list[str]]:
        """model_id -> list of endpoint names offering it."""
        out: dict[str, list[str]] = {}
        with self._lock:
            for e in self.enabled_ordered():
                for m in e.models:
                    out.setdefault(m, []).append(e.name)
        return out

    def ordered_models(self) -> list[str]:
        """Discovered models in user order for display.

        Explicit user model order comes first; any model not yet in the order
        (newly discovered) is appended in sorted order so it never disappears
        from the window. Includes models from enabled endpoints regardless of
        online state (down hosts keep their last-known models visible).
        """
        with self._lock:
            available = list(self.all_models().keys())
            result = [m for m in self.model_order if m in available]
            seen = set(result)
            for m in sorted(available):
                if m not in seen:
                    seen.add(m)
                    result.append(m)
            return result

    def fallback_model_order(self) -> list[str]:
        """The only fallback candidate: the default model, or nothing.

        A missing requested model may be served by the configured default when
        that default is enabled and an online endpoint currently has it. There
        is no chain of other models. An unset, disabled, or offline default
        means nothing is substituted.
        """
        default = self.default_model
        if not default or self.model_disabled(default):
            return []
        if self.find_online_endpoints_with_model(default):
            return [default]
        return []
