from __future__ import annotations

import os
from datetime import datetime, timezone


def node_metric_stale_seconds() -> float:
    try:
        v = float(os.environ.get("GRAPE_NODE_TMP_STALE_SECONDS", "3600") or 3600)
        return v if v > 0 else 3600.0
    except (TypeError, ValueError):
        return 3600.0


def last_seen_stale(raw) -> bool:
    try:
        _s = str(raw or "").strip().replace("Z", "+00:00")
        if not _s:
            return False
        dt = datetime.fromisoformat(_s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception:
        return False
    return age > node_metric_stale_seconds()


def drop_node_series(gauges, host: str) -> None:
    for _gauge in gauges:
        _remove = getattr(_gauge, "remove", None)
        if _remove is None:
            continue
        try:
            _remove(host)
        except Exception:
            continue
