"""Thread-safe access/request statistics and ring buffer of recent accesses."""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

# Access-table cells. Timestamps are Unix time; the operator reads them in
# Europe/Berlin, day and month plus hour and minute only.
_ACCESS_ZONE = ZoneInfo("Europe/Berlin")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MODEL_CELL_CHARS = 20


def _clip_cell(value: str, limit: int = _MODEL_CELL_CHARS) -> str:
    """Keep a table cell to about `limit` characters, then cut it off."""
    text = value or "-"
    if len(text) <= limit:
        return text
    if limit < 2:
        return text[:limit]
    return text[: limit - 1] + "…"


def _access_when(ts: float) -> str:
    """Compact timestamp: ``4 Dec 07:11``. No year, no seconds."""
    dt = datetime.fromtimestamp(ts, _ACCESS_ZONE)
    return f"{dt.day} {_MONTHS[dt.month - 1]} {dt:%H:%M}"


@dataclass
class AccessRecord:
    ts: float
    endpoint_name: str
    requested_model: str
    served_model: str
    action: str            # chat, embeddings, models, ...
    status: int
    duration_ms: float
    tokens_in: int = 0
    tokens_out: int = 0
    note: str = ""
    source_ip: str = ""    # client address that made the request
    # Inspect detail: full prompt/reply for the ACCESS window.
    prompt: str = ""
    reply: str = ""
    usage_raw: dict = field(default_factory=dict)
    # Stable id so the TUI/web can fetch full prompt/reply detail on demand.
    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def as_row(self) -> tuple:
        return (_access_when(self.ts), self.source_ip or "-",
                _clip_cell(self.requested_model),
                _clip_cell(self.served_model))

    def to_dict(self, *, include_detail: bool = False) -> dict:
        d = {
            "id": self.id,
            "ts": self.ts,
            "endpoint_name": self.endpoint_name,
            "requested_model": self.requested_model,
            "served_model": self.served_model,
            "action": self.action,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "note": self.note,
            "source_ip": self.source_ip,
        }
        if include_detail:
            d.update({"prompt": self.prompt, "reply": self.reply,
                      "usage_raw": self.usage_raw})
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "AccessRecord":
        return cls(
            ts=float(d.get("ts", 0.0)),
            endpoint_name=d.get("endpoint_name", "") or "",
            requested_model=d.get("requested_model", "") or "",
            served_model=d.get("served_model", "") or "",
            action=d.get("action", "") or "",
            status=int(d.get("status", 0) or 0),
            duration_ms=float(d.get("duration_ms", 0.0) or 0.0),
            tokens_in=int(d.get("tokens_in", 0) or 0),
            tokens_out=int(d.get("tokens_out", 0) or 0),
            note=d.get("note", "") or "",
            source_ip=d.get("source_ip", "") or "",
            prompt=d.get("prompt", "") or "",
            reply=d.get("reply", "") or "",
            usage_raw=d.get("usage_raw") or {},
            id=d.get("id") or uuid.uuid4().hex,
        )


@dataclass
class EndpointStats:
    endpoint_id: str
    name: str
    requests: int = 0
    errors: int = 0
    total_duration_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    # Prometheus-derived (when scrape available)
    metric_up: bool = False
    vllm_tokens_s: Optional[float] = None
    vllm_queue: Optional[int] = None
    vllm_running: Optional[int] = None
    gpu_util: Optional[float] = None
    metric_raw: dict = field(default_factory=dict)

    @property
    def avg_latency_ms(self) -> Optional[float]:
        if self.requests:
            return self.total_duration_ms / self.requests
        return None


class Stats:
    """Keeps per-endpoint counters and a bounded access log."""

    def __init__(self, max_log: int = 500) -> None:
        self._lock = threading.RLock()
        self._endpoints: dict[str, EndpointStats] = {}
        self._log: deque[AccessRecord] = deque(maxlen=max_log)
        self._start = time.time()

    def upsert_endpoint(self, ep_id: str, name: str) -> EndpointStats:
        with self._lock:
            s = self._endpoints.get(ep_id)
            if s is None:
                s = EndpointStats(endpoint_id=ep_id, name=name)
                self._endpoints[ep_id] = s
            elif s.name != name:
                s.name = name
            return s

    def record(self, rec: AccessRecord) -> None:
        with self._lock:
            s = self._endpoints.get(rec.endpoint_name)
            # match by endpoint_name; fall back to upsert by name
            if s is None:
                # find by name among known
                s = next((x for x in self._endpoints.values() if x.name == rec.endpoint_name), None)
                if s is None:
                    s = EndpointStats(endpoint_id=rec.endpoint_name, name=rec.endpoint_name)
                    self._endpoints[rec.endpoint_name] = s
            s.requests += 1
            if rec.status >= 400 or rec.status == 0:
                s.errors += 1
            s.total_duration_ms += rec.duration_ms
            s.tokens_in += rec.tokens_in
            s.tokens_out += rec.tokens_out
            self._log.append(rec)

    def all_stats(self) -> list[EndpointStats]:
        with self._lock:
            return list(self._endpoints.values())

    def stats_for(self, ep_id: str) -> Optional[EndpointStats]:
        with self._lock:
            return self._endpoints.get(ep_id)

    def recent(self, n: int = 20) -> list[AccessRecord]:
        with self._lock:
            return list(self._log)[-n:]

    def get_record(self, record_id: str) -> Optional[AccessRecord]:
        with self._lock:
            return next((r for r in self._log if r.id == record_id), None)

    def snapshot(self, n: int = 200, *, include_detail: bool = False) -> dict:
        """Serialisable stats + recent access records for the control plane."""
        with self._lock:
            return {
                "uptime": time.time() - self._start,
                "endpoints": [
                    {"endpoint_id": s.endpoint_id, "name": s.name,
                     "requests": s.requests, "errors": s.errors,
                     "avg_latency_ms": s.avg_latency_ms,
                     "tokens_in": s.tokens_in, "tokens_out": s.tokens_out}
                    for s in self._endpoints.values()
                ],
                "access": [r.to_dict(include_detail=include_detail)
                           for r in list(self._log)[-n:]],
            }

    @classmethod
    def from_records(cls, records: list[dict], max_log: int = 500) -> "Stats":
        """Build a read-only Stats view from daemon access records."""
        s = cls(max_log=max_log)
        with s._lock:
            for d in records:
                s._log.append(AccessRecord.from_dict(d))
        return s

    @property
    def uptime(self) -> float:
        return time.time() - self._start
