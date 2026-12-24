import os
import threading
import time
from datetime import datetime, timezone

try:
    from prometheus_client import Gauge
except Exception:
    from src.domains.insight.observability import Gauge

DEFAULT_STALE_SECONDS = 120.0

_gauges = None
_sampling_lock = threading.Lock()
_known_keys: set = set()


def stale_seconds() -> float:
    raw = (os.environ.get("RUNTIME_DISK_REPORT_STALE_SECONDS") or "").strip()
    try:
        return max(1.0, float(raw)) if raw else DEFAULT_STALE_SECONDS
    except ValueError:
        return DEFAULT_STALE_SECONDS


def install(registry) -> None:
    global _gauges
    if _gauges is not None:
        return
    _gauges = {
        "avail": Gauge(
            "grape_runtime_disk_avail_bytes",
            "Root filesystem available bytes reported by the worker heartbeat.",
            ["host", "runtime_id", "stale"], registry=registry),
        "total": Gauge(
            "grape_runtime_disk_total_bytes",
            "Root filesystem total bytes reported by the worker heartbeat.",
            ["host", "runtime_id", "stale"], registry=registry),
        "used_percent": Gauge(
            "grape_runtime_disk_used_percent",
            "Root filesystem used percentage (0-100); stale=1 series are zeroed.",
            ["host", "runtime_id", "stale"], registry=registry),
        "inode_avail": Gauge(
            "grape_runtime_disk_inode_avail",
            "Root filesystem available inodes (POSIX only; 0 when unknown).",
            ["host", "runtime_id", "stale"], registry=registry),
    }


def _parse_iso(value) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _snapshot_rows() -> list:
    try:
        from src.domains.runtime import public as runtime_public

        return runtime_public.disk_sampler_snapshot_any()
    except Exception:
        return []


def _used_percent(avail, total) -> float:
    try:
        a, t = float(avail), float(total)
    except (TypeError, ValueError):
        return 0.0
    if t <= 0:
        return 0.0
    return round(max(0.0, min(100.0, (t - a) / t * 100.0)), 2)


def evaluate_rows(rows, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else float(now)
    threshold = stale_seconds()
    out: list[dict] = []
    for row in rows or []:
        try:
            _cid, rid, host, avail, total, inode_avail, _inode_total, reported, _state = row
        except (TypeError, ValueError):
            continue
        host = str(host or "unknown")
        try:
            rid_int = int(rid or 0)
        except (TypeError, ValueError):
            rid_int = 0
        reported_ts = _parse_iso(reported)
        try:
            total_f = float(total or 0)
        except (TypeError, ValueError):
            total_f = 0.0
        has_data = avail is not None and total is not None and total_f > 0
        try:
            avail_i = int(avail or 0) if has_data else 0
            total_i = int(total_f) if has_data else 0
            inode_i = int(inode_avail) if inode_avail is not None else 0
        except (TypeError, ValueError):
            has_data, avail_i, total_i, inode_i = False, 0, 0, 0
        stale = not has_data
        if has_data and reported_ts is not None:
            stale = (now - reported_ts) > threshold
        out.append({
            "host": host,
            "runtime_id": rid_int,
            "stale": 1 if stale else 0,
            "avail": avail_i,
            "total": total_i,
            "used_percent": _used_percent(avail, total) if has_data else 0.0,
            "inode_avail": inode_i,
        })
    return out


def _set_series(gauge, host: str, runtime_id: int, stale: int, value) -> None:
    gauge.labels(host=host, runtime_id=str(runtime_id), stale=str(stale)).set(value)


def collect_node_disk(rows=None, now: float | None = None) -> None:
    if _gauges is None:
        return
    try:
        with _sampling_lock:
            evaluated = evaluate_rows(_snapshot_rows() if rows is None else rows, now=now)
            current = {(r["host"], r["runtime_id"]): r for r in evaluated}
            _known_keys.update(current)
            retired: set = set()
            for key in list(_known_keys):
                item = current.get(key)
                if item is None:
                    retired.add(key)
                host, rid = key
                for stale_variant in (0, 1):
                    if item is not None and item["stale"] == stale_variant:
                        avail = item["avail"] if stale_variant == 0 else 0
                        total = item["total"] if stale_variant == 0 else 0
                        used = item["used_percent"] if stale_variant == 0 else 0
                        inode = item["inode_avail"] if stale_variant == 0 else 0
                        _set_series(_gauges["avail"], host, rid, stale_variant, avail)
                        _set_series(_gauges["total"], host, rid, stale_variant, total)
                        _set_series(_gauges["used_percent"], host, rid, stale_variant, used)
                        _set_series(_gauges["inode_avail"], host, rid, stale_variant, inode)
                    else:
                        _set_series(_gauges["avail"], host, rid, stale_variant, 0)
                        _set_series(_gauges["total"], host, rid, stale_variant, 0)
                        _set_series(_gauges["used_percent"], host, rid, stale_variant, 0)
                        _set_series(_gauges["inode_avail"], host, rid, stale_variant, 0)
            _known_keys.difference_update(retired)
    except Exception:
        return


def max_used_percent(rows=None, now: float | None = None) -> float | None:
    evaluated = evaluate_rows(_snapshot_rows() if rows is None else rows, now=now)
    values = [r["used_percent"] for r in evaluated if not r["stale"] and r["total"] > 0]
    return max(values) if values else None


def reset_known_keys() -> None:
    with _sampling_lock:
        _known_keys.clear()
