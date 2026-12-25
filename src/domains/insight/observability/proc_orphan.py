from __future__ import annotations

import logging

try:
    from prometheus_client import Gauge
except Exception:
    from src.domains.insight.observability import Gauge

from src.domains.insight.observability.node_series import (
    drop_node_series as _drop_node_series_shared,
    last_seen_stale as _last_seen_stale,
)

log = logging.getLogger("devops-bot")

_SNAPSHOT_FIELDS = ("proc_orphan_removed_total", "proc_orphan_kept_total",
                    "proc_orphan_escalated_total", "proc_orphan_failed_total")

_local_gauges: dict = {}
_node_gauges: dict = {}
_exported_node_hosts: set[str] = set()


def install(registry) -> None:
    if _local_gauges:
        return
    for field in _SNAPSHOT_FIELDS:
        _local_gauges[field] = Gauge(
            f"grape_{field}",
            f"Processes handled by this process's most recent orphan sweep ({field}).",
            registry=registry)
        _node_gauges[field] = Gauge(
            f"grape_node_{field}",
            f"Processes handled by a worker node's most recent orphan sweep ({field}), "
            "reported by heartbeat.",
            ["host"], registry=registry)


def collect_proc_orphan_metrics() -> None:
    if not _local_gauges:
        return
    try:
        try:
            from src.domains.runtime.engine.cleanup import proc_orphan_metrics_snapshot
            snap = proc_orphan_metrics_snapshot()
            for field, gauge in _local_gauges.items():
                gauge.set(int(snap.get(field, 0) or 0))
        except Exception as e:
            log.debug(f"proc_orphan local gauge sample skipped: {e}")
        _collect_node_metrics()
    except Exception:
        return


def _drop_node_series(host: str) -> None:
    _drop_node_series_shared(tuple(_node_gauges.values()), host)


def _collect_node_metrics() -> None:
    global _exported_node_hosts
    if not _node_gauges:
        return
    try:
        from src.domains.runtime import public as _rt_public
        rows = _rt_public.read_all_any("runtime_credentials_proc_orphan_rows")
    except Exception:
        return
    width = len(_SNAPSHOT_FIELDS)
    best: dict[str, tuple] = {}
    for row in rows or []:
        values = list(row) + [None] * (width + 3)
        device_name, name = values[0], values[1]
        counts = values[2:2 + width]
        last_seen = values[2 + width]
        host = str(device_name or name or "unknown")
        if _last_seen_stale(last_seen):
            continue
        rank = _to_int(counts[0])
        current = best.get(host)
        if current is None or rank > current[0]:
            best[host] = (rank, counts)
    for host in _exported_node_hosts - set(best):
        _drop_node_series(host)
    for host, (_rank, counts) in best.items():
        for field, value in zip(_SNAPSHOT_FIELDS, counts):
            gauge = _node_gauges.get(field)
            if gauge is not None:
                gauge.labels(host=host).set(_to_int(value))
    _exported_node_hosts = set(best)


def _to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
