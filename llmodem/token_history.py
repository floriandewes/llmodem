"""Persistent time-series token generation statistics (minute, hour, day, month).

Stored alongside ``config.json`` in ``token-stats.json`` so generated-token
history survives restarts of both upstream endpoints and the llmodem daemon.
Counters are only cleared when the user explicitly resets them or deletes an
endpoint.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from .endpoints import Registry

# Retention bounds per granularity (keep a small buffer above the display window).
_RETENTION = {
    "minute": 120,   # display: 60 minutes
    "hour": 72,      # display: 24 hours
    "day": 90,       # display: 30 days
    "month": 24,     # display: 12 months
}

_DISPLAY_COUNTS = {
    "minute": 60,
    "hour": 24,
    "day": 30,
    "month": 12,
}

_UNKNOWN_MODEL = ""


def _utc_dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def _bucket_keys(ts: float) -> dict[str, str]:
    dt = _utc_dt(ts)
    return {
        "minute": str(int(ts // 60) * 60),
        "hour": str(int(ts // 3600) * 3600),
        "day": dt.strftime("%Y-%m-%d"),
        "month": dt.strftime("%Y-%m"),
    }


def _month_shift(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    return total // 12, (total % 12) + 1


def _clean_nested_buckets(raw: Any) -> dict[str, dict[str, dict[str, dict[str, int]]]]:
    out: dict[str, dict[str, dict[str, dict[str, int]]]] = {
        g: {} for g in _RETENTION
    }
    if not isinstance(raw, dict):
        return out
    for g in _RETENTION:
        g_map = raw.get(g)
        if not isinstance(g_map, dict):
            continue
        for bkey, eps in g_map.items():
            if not isinstance(bkey, str) or not isinstance(eps, dict):
                continue
            ep_clean: dict[str, dict[str, int]] = {}
            for ep_id, models in eps.items():
                if not isinstance(ep_id, str) or not isinstance(models, dict):
                    continue
                m_clean: dict[str, int] = {}
                for m, count in models.items():
                    if not isinstance(m, str):
                        continue
                    try:
                        val = int(count)
                    except (TypeError, ValueError):
                        continue
                    if val > 0:
                        m_clean[m] = val
                if m_clean:
                    ep_clean[ep_id] = m_clean
            if ep_clean:
                out[g][bkey] = ep_clean
    return out


class TokenHistory:
    """Thread-safe persistent bucketed store of generated tokens."""

    def __init__(self, path: Path, *, autoload: bool = True) -> None:
        self._path = path
        self._lock = threading.RLock()
        self._buckets: dict[str, dict[str, dict[str, dict[str, int]]]] = {
            g: {} for g in _RETENTION
        }
        if autoload:
            self.load()

    def load(self) -> None:
        with self._lock:
            if not self._path.exists():
                return
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 - corrupt file starts fresh
                return
            if isinstance(data, dict):
                self._buckets = _clean_nested_buckets(data.get("buckets"))

    def save(self) -> None:
        with self._lock:
            payload = {"version": 1, "buckets": self._buckets}
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, self._path)
            try:
                os.chmod(self._path, 0o600)
            except OSError:  # pragma: no cover - non-POSIX
                pass

    def _prune(self, now: float) -> None:
        """Drop buckets older than each granularity's retention window."""
        min_minute = int(now // 60) * 60 - (_RETENTION["minute"] * 60)
        for k in list(self._buckets["minute"]):
            try:
                if int(k) < min_minute:
                    del self._buckets["minute"][k]
            except ValueError:
                del self._buckets["minute"][k]

        min_hour = int(now // 3600) * 3600 - (_RETENTION["hour"] * 3600)
        for k in list(self._buckets["hour"]):
            try:
                if int(k) < min_hour:
                    del self._buckets["hour"][k]
            except ValueError:
                del self._buckets["hour"][k]

        now_dt = _utc_dt(now)
        min_day = (now_dt - timedelta(days=_RETENTION["day"])).strftime("%Y-%m-%d")
        for k in list(self._buckets["day"]):
            if k < min_day:
                del self._buckets["day"][k]

        y, m = _month_shift(now_dt.year, now_dt.month, -_RETENTION["month"])
        min_month = f"{y:04d}-{m:02d}"
        for k in list(self._buckets["month"]):
            if k < min_month:
                del self._buckets["month"][k]

    def record(
        self,
        ep_id: str,
        model: str,
        delta: int,
        *,
        ts: Optional[float] = None,
        persist: bool = True,
    ) -> None:
        if delta <= 0 or not ep_id:
            return
        now = time.time() if ts is None else float(ts)
        keys = _bucket_keys(now)
        m_key = (model or "").strip() or _UNKNOWN_MODEL
        with self._lock:
            for g, bkey in keys.items():
                ep_map = self._buckets[g].setdefault(bkey, {})
                m_map = ep_map.setdefault(ep_id, {})
                m_map[m_key] = m_map.get(m_key, 0) + int(delta)
            self._prune(now)
            if persist:
                self.save()

    def reset_endpoint(self, ep_id: str, *, persist: bool = True) -> None:
        if not ep_id:
            return
        with self._lock:
            changed = False
            for g_map in self._buckets.values():
                for bkey in list(g_map):
                    if ep_id in g_map[bkey]:
                        del g_map[bkey][ep_id]
                        changed = True
                        if not g_map[bkey]:
                            del g_map[bkey]
            if changed and persist:
                self.save()

    def reset_model(
        self,
        model: str,
        *,
        single_model_ep_ids: Optional[set[str]] = None,
        persist: bool = True,
    ) -> None:
        model = (model or "").strip()
        if not model:
            return
        single_ids = single_model_ep_ids or set()
        with self._lock:
            changed = False
            for g_map in self._buckets.values():
                for bkey in list(g_map):
                    ep_map = g_map[bkey]
                    for ep_id in list(ep_map):
                        if ep_id in single_ids:
                            del ep_map[ep_id]
                            changed = True
                            continue
                        if model in ep_map[ep_id]:
                            del ep_map[ep_id][model]
                            changed = True
                            if not ep_map[ep_id]:
                                del ep_map[ep_id]
                    if not ep_map:
                        del g_map[bkey]
            if changed and persist:
                self.save()

    def reset_all(self, *, persist: bool = True) -> None:
        with self._lock:
            self._buckets = {g: {} for g in _RETENTION}
            if persist:
                self.save()

    def _sum_bucket(
        self,
        granularity: str,
        bkey: str,
        *,
        model_filter: Optional[str] = None,
        valid_ep_ids: Optional[set[str]] = None,
    ) -> int:
        ep_map = self._buckets[granularity].get(bkey)
        if not ep_map:
            return 0
        total = 0
        for ep_id, m_map in ep_map.items():
            if valid_ep_ids is not None and ep_id not in valid_ep_ids:
                continue
            if model_filter:
                total += m_map.get(model_filter, 0)
            else:
                total += sum(m_map.values())
        return total

    def _sum_keys_by_model(
        self,
        granularity: str,
        bkeys: list[str],
        *,
        valid_ep_ids: Optional[set[str]] = None,
    ) -> dict[str, int]:
        out: dict[str, int] = {}
        g_map = self._buckets[granularity]
        for bkey in bkeys:
            ep_map = g_map.get(bkey)
            if not ep_map:
                continue
            for ep_id, m_map in ep_map.items():
                if valid_ep_ids is not None and ep_id not in valid_ep_ids:
                    continue
                for m, count in m_map.items():
                    if m:
                        out[m] = out.get(m, 0) + count
        return out

    def snapshot(
        self,
        registry: "Registry",
        *,
        now: Optional[float] = None,
        model: Optional[str] = None,
    ) -> dict[str, Any]:
        """Build a complete JSON-serializable summary for TUI and Web UI."""
        now_ts = time.time() if now is None else float(now)
        now_dt = _utc_dt(now_ts)
        model_filter = (model or "").strip() or None

        eps = registry.ordered()
        valid_ep_ids = {e.id for e in eps}

        cur_min = int(now_ts // 60) * 60
        cur_hour = int(now_ts // 3600) * 3600

        min_slots = [
            cur_min - (i * 60)
            for i in range(_DISPLAY_COUNTS["minute"] - 1, -1, -1)
        ]
        hour_slots = [
            cur_hour - (i * 3600)
            for i in range(_DISPLAY_COUNTS["hour"] - 1, -1, -1)
        ]
        day_dts = [
            (now_dt - timedelta(days=i)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            for i in range(_DISPLAY_COUNTS["day"] - 1, -1, -1)
        ]
        month_ym = [
            _month_shift(now_dt.year, now_dt.month, -i)
            for i in range(_DISPLAY_COUNTS["month"] - 1, -1, -1)
        ]

        with self._lock:
            minute_series = [
                {
                    "key": str(t),
                    "ts": t,
                    "label": _utc_dt(t).strftime("%H:%M"),
                    "tokens": self._sum_bucket(
                        "minute", str(t), model_filter=model_filter,
                        valid_ep_ids=valid_ep_ids,
                    ),
                }
                for t in min_slots
            ]
            hour_series = [
                {
                    "key": str(t),
                    "ts": t,
                    "label": _utc_dt(t).strftime("%H:00"),
                    "tokens": self._sum_bucket(
                        "hour", str(t), model_filter=model_filter,
                        valid_ep_ids=valid_ep_ids,
                    ),
                }
                for t in hour_slots
            ]
            day_series = [
                {
                    "key": d.strftime("%Y-%m-%d"),
                    "ts": int(d.timestamp()),
                    "label": d.strftime("%m-%d"),
                    "tokens": self._sum_bucket(
                        "day", d.strftime("%Y-%m-%d"),
                        model_filter=model_filter,
                        valid_ep_ids=valid_ep_ids,
                    ),
                }
                for d in day_dts
            ]
            month_series = [
                {
                    "key": f"{y:04d}-{m:02d}",
                    "ts": int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp()),
                    "label": f"{y:04d}-{m:02d}",
                    "tokens": self._sum_bucket(
                        "month", f"{y:04d}-{m:02d}",
                        model_filter=model_filter,
                        valid_ep_ids=valid_ep_ids,
                    ),
                }
                for y, m in month_ym
            ]

            m_1m = self._sum_keys_by_model(
                "minute", [str(cur_min)], valid_ep_ids=valid_ep_ids)
            m_1h = self._sum_keys_by_model(
                "minute", [str(t) for t in min_slots],
                valid_ep_ids=valid_ep_ids)
            m_24h = self._sum_keys_by_model(
                "hour", [str(t) for t in hour_slots],
                valid_ep_ids=valid_ep_ids)
            m_7d = self._sum_keys_by_model(
                "day", [d.strftime("%Y-%m-%d") for d in day_dts[-7:]],
                valid_ep_ids=valid_ep_ids)
            m_30d = self._sum_keys_by_model(
                "day", [d.strftime("%Y-%m-%d") for d in day_dts],
                valid_ep_ids=valid_ep_ids)

        last_1m = minute_series[-1]["tokens"] if minute_series else 0
        last_1h = sum(p["tokens"] for p in minute_series)
        last_24h = sum(p["tokens"] for p in hour_series)
        last_7d = sum(p["tokens"] for p in day_series[-7:])
        last_30d = sum(p["tokens"] for p in day_series)

        if model_filter:
            all_time = registry.model_tokens_generated(model_filter)
        else:
            all_time = sum(e.tokens_generated for e in eps)

        all_model_eps = registry.all_models()
        known_models = set(all_model_eps.keys())
        for e in eps:
            known_models.update(e.model_tokens.keys())
        known_models.update(m_30d.keys())
        known_models.discard("")

        model_rows = []
        for m_name in known_models:
            total = registry.model_tokens_generated(m_name)
            model_rows.append({
                "model": m_name,
                "total": total,
                "last_1m": m_1m.get(m_name, 0),
                "last_1h": m_1h.get(m_name, 0),
                "last_24h": m_24h.get(m_name, 0),
                "last_7d": m_7d.get(m_name, 0),
                "last_30d": m_30d.get(m_name, 0),
                "endpoints": list(all_model_eps.get(m_name, [])),
            })
        model_rows.sort(key=lambda r: (-r["total"], r["model"]))

        return {
            "now": now_ts,
            "model_filter": model_filter,
            "totals": {
                "last_1m": last_1m,
                "last_1h": last_1h,
                "last_24h": last_24h,
                "last_7d": last_7d,
                "last_30d": last_30d,
                "all_time": all_time,
                "avg_per_min": round(last_1h / 60.0, 2),
                "avg_per_hour": round(last_24h / 24.0, 2),
                "avg_per_day": round(last_30d / 30.0, 2),
            },
            "series": {
                "minute": minute_series,
                "hour": hour_series,
                "day": day_series,
                "month": month_series,
            },
            "models": model_rows,
        }
