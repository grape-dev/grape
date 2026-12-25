from __future__ import annotations

try:
    from prometheus_client import Gauge
except Exception:
    from src.domains.insight.observability import Gauge

from src.domains.insight.observability.node_series import (
    drop_node_series as _drop_node_series_shared,
    last_seen_stale as _last_seen_stale,
)

_local_dirs_gauge = None
_local_bytes_gauge = None
_node_dirs_gauge = None
_node_bytes_gauge = None
_exported_node_hosts: set[str] = set()


def install(registry) -> None:
    global _local_dirs_gauge, _local_bytes_gauge, _node_dirs_gauge, _node_bytes_gauge
    if _local_dirs_gauge is not None:
        return
    _local_dirs_gauge = Gauge(
        "grape_codearts_tasks_residual_dirs",
        "Codearts per-task data directories left under CODEARTS_TASKS_DIR, as seen by "
        "this process's most recent sweeper scan.",
        registry=registry)
    _local_bytes_gauge = Gauge(
        "grape_codearts_tasks_residual_bytes",
        "Bytes occupied by codearts per-task data directories, as seen by this process's "
        "most recent sweeper scan.",
        registry=registry)
    _node_dirs_gauge = Gauge(
        "grape_node_codearts_tasks_residual_dirs",
        "Codearts per-task data directories left on a worker node (reported by heartbeat).",
        ["host"], registry=registry)
    _node_bytes_gauge = Gauge(
        "grape_node_codearts_tasks_residual_bytes",
        "Bytes occupied by codearts per-task data directories on a worker node "
        "(reported by heartbeat).",
        ["host"], registry=registry)


def collect_codearts_tasks_metrics() -> None:
    if _local_dirs_gauge is None:
        return
    try:
        try:
            from src.domains.runtime.engine.cleanup import codearts_tasks_metrics_snapshot
            snap = codearts_tasks_metrics_snapshot()
            _local_dirs_gauge.set(int(snap.get("codearts_tasks_residual_dirs", 0)))
            _local_bytes_gauge.set(float(snap.get("codearts_tasks_residual_bytes", 0.0)))
        except Exception:
            pass
        _collect_node_metrics()
    except Exception:
        return


def _drop_node_series(host: str) -> None:
    _drop_node_series_shared((_node_dirs_gauge, _node_bytes_gauge), host)


def _collect_node_metrics() -> None:
    global _exported_node_hosts
    if _node_dirs_gauge is None or _node_bytes_gauge is None:
        return
    try:
        from src.domains.runtime import public as _rt_public
        rows = _rt_public.read_all_any("runtime_credentials_codearts_tasks_rows")
    except Exception:
        return
    best: dict[str, tuple] = {}
    for row in rows or []:
        values = list(row) + [None] * 5
        device_name, name, dirs, bytes_val, last_seen = values[:5]
        host = str(device_name or name or "unknown")
        if _last_seen_stale(last_seen):
            continue
        try:
            rank = float(bytes_val or 0)
        except (TypeError, ValueError):
            rank = 0.0
        current = best.get(host)
        if current is None or rank > current[0]:
            best[host] = (rank, dirs)
    for host in _exported_node_hosts - set(best):
        _drop_node_series(host)
    for host, (_bytes, dirs) in best.items():
        try:
            dirs_val = int(dirs or 0)
        except (TypeError, ValueError):
            dirs_val = 0
        try:
            bytes_val = float(_bytes or 0)
        except (TypeError, ValueError):
            bytes_val = 0.0
        _node_dirs_gauge.labels(host=host).set(dirs_val)
        _node_bytes_gauge.labels(host=host).set(bytes_val)
    _exported_node_hosts = set(best)
