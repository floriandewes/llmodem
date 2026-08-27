"""Thread-safe access/request statistics and ring buffer of recent accesses."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional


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
    # Inspect detail: bounded previews of what was sent / returned.
    prompt: str = ""
    reply: str = ""
    usage_raw: dict = field(default_factory=dict)

    def as_row(self) -> tuple:
        t = time.strftime("%H:%M:%S", time.localtime(self.ts))
        return (t, self.endpoint_name, self.requested_model or "-",
                self.served_model or "-", self.action, f"{self.status}",
                f"{self.duration_ms:.0f}ms", self.note)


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

    @property
    def uptime(self) -> float:
        return time.time() - self._start
