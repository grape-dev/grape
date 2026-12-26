
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from src.kernel.config import log

RETENTION_DAYS = 7
SAMPLE_INTERVAL_SEC = 60

RANGE_SPECS = {
    "1h":  (3600, 60),
    "6h":  (6 * 3600, 300),
    "24h": (24 * 3600, 900),
    "7d":  (7 * 86400, 3600),
}
DEFAULT_RANGE = "6h"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _dt(raw: Any) -> Optional[datetime]:
    from src.kernel.time_utils import normalize_event_time
    s = normalize_event_time(raw)
    if not s or not isinstance(s, str):
        return None
    try:
        d = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


ONLINE_WINDOW_SEC = 900


def snapshot_runtimes() -> Dict[str, int]:
    from src.domains.runtime.public import runtime_credential_sample_rows_any
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    now = _now()
    now_iso = now.isoformat()
    inserted = 0
    try:
        rows = runtime_credential_sample_rows_any()
    except Exception as e:
        log.warning(f"obs snapshot_runtimes failed: {e}")
        return {"inserted": inserted}
    from src.kernel.time_utils import normalize_event_time
    prepared: List[tuple] = []
    for rid, device, cpu, mem, disk, bw, health, status, last_seen in rows:
        online = 0
        try:
            _ls = normalize_event_time(last_seen)
            _d = datetime.fromisoformat(str(_ls).replace("Z", "+00:00")) if _ls else None
            if _d is not None:
                if _d.tzinfo is None:
                    _d = _d.replace(tzinfo=timezone.utc)
                online = 1 if (now - _d).total_seconds() <= ONLINE_WINDOW_SEC else 0
        except Exception:
            online = 0
        try:
            prepared.append(
                (int(rid), device or "", now_iso,
                 float(cpu or 0), float(mem or 0), float(disk or 0),
                 float(bw or 0), int(health or 0), status or "", int(online))
            )
        except Exception:
            continue
    try:
        with db_lock:
            c = db.cursor()
            for params in prepared:
                try:
                    online = 0
                    try:
                        from src.kernel.time_utils import normalize_event_time
                        _ls = normalize_event_time(last_seen)
                        _d = datetime.fromisoformat(str(_ls).replace("Z", "+00:00")) if _ls else None
                        if _d is not None:
                            if _d.tzinfo is None:
                                _d = _d.replace(tzinfo=timezone.utc)
                            online = 1 if (now - _d).total_seconds() <= ONLINE_WINDOW_SEC else 0
                    except Exception:
                        online = 0
                    c.execute(
                        "INSERT INTO obs_runtime_samples (runtime_id, device_name, sampled_at,"
                        " cpu_percent, memory_percent, disk_percent, bandwidth_percent,"
                        " health_score, status, online) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        params)
                    inserted += 1
                except Exception:
                    pass
            try:
                cutoff = (now - timedelta(days=RETENTION_DAYS)).isoformat()
                c.execute("DELETE FROM obs_runtime_samples WHERE sampled_at < ?", (cutoff,))
            except Exception:
                pass
            db.commit()
    except Exception as e:
        log.warning(f"obs snapshot_runtimes failed: {e}")
    return {"inserted": inserted}


def runtime_history(runtime_ids: List[int], range_str: str = DEFAULT_RANGE) -> Dict[str, Any]:
    rng = range_str if range_str in RANGE_SPECS else DEFAULT_RANGE
    span, bucket = RANGE_SPECS[rng]
    now = _now()
    start = now - timedelta(seconds=span)
    nbuckets = max(1, span // bucket)
    buckets = [start + timedelta(seconds=i * bucket) for i in range(nbuckets)]
    bx = {b.isoformat(): i for i, b in enumerate(buckets)}

    series: Dict[str, Dict[str, List[Optional[float]]]] = {}
    for rid in runtime_ids:
        series[str(rid)] = {"cpu": [None] * nbuckets, "mem": [None] * nbuckets,
                            "disk": [None] * nbuckets, "health": [None] * nbuckets}
    if not runtime_ids:
        return {"range": rng, "bucket_seconds": bucket, "buckets": [b.isoformat() for b in buckets],
                "series": series}
    acc: Dict[str, Dict[int, Dict[str, float]]] = {}
    ph = ",".join("?" * len(runtime_ids))
    _start_iso = start.isoformat()
    _start_raw = start.strftime("%Y-%m-%d %H:%M:%S")
    try:
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        with db_lock:
            c = db.cursor()
            c.execute("SELECT runtime_id, sampled_at, cpu_percent, memory_percent, disk_percent,"
                      f" health_score FROM obs_runtime_samples WHERE runtime_id IN ({ph})"
                      " AND (sampled_at >= ? OR sampled_at >= ?)",
                      tuple(int(x) for x in runtime_ids) + (_start_iso, _start_raw))
            rows = c.fetchall()
        for rid, sampled_at, cpu, mem, disk, health in rows:
            sdt = _dt(sampled_at)
            if not sdt or sdt < start or sdt > now:
                continue
            i = bx.get((start + timedelta(seconds=(int((sdt - start).total_seconds()) // bucket) * bucket)).isoformat())
            if i is None:
                continue
            key = str(rid)
            slot = acc.setdefault(key, {}).setdefault(i, {"cpu": 0.0, "mem": 0.0, "disk": 0.0,
                                                          "health": 0.0, "n": 0})
            slot["cpu"] += float(cpu or 0)
            slot["mem"] += float(mem or 0)
            slot["disk"] += float(disk or 0)
            slot["health"] += float(health or 0)
            slot["n"] += 1
    except Exception as e:
        log.warning(f"obs runtime_history failed: {e}")

    for key, slots in acc.items():
        for i, slot in slots.items():
            n = slot["n"] or 1
            s = series.get(key)
            if not s:
                continue
            s["cpu"][i] = round(slot["cpu"] / n, 1)
            s["mem"][i] = round(slot["mem"] / n, 1)
            s["disk"][i] = round(slot["disk"] / n, 1)
            s["health"][i] = round(slot["health"] / n, 1)
    return {"range": rng, "bucket_seconds": bucket, "buckets": [b.isoformat() for b in buckets],
            "series": series}