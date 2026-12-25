import os
import shutil

try:
    from prometheus_client import Gauge
except Exception:
    from src.domains.insight.observability import Gauge

from src.domains.insight.observability.node_series import (
    drop_node_series as _drop_node_series_shared,
    last_seen_stale as _last_seen_stale,
)

_tmp_ratio_gauge = None
_janitor_items_gauge = None
_janitor_bytes_gauge = None
_session_space_fallback_gauge = None
_session_high_usage_gauge = None
_session_unavailable_gauge = None
_node_ratio_gauge = None
_node_janitor_items_gauge = None
_node_janitor_bytes_gauge = None
_node_session_space_fallback_gauge = None
_node_session_high_usage_gauge = None
_node_session_unavailable_gauge = None
_exported_node_hosts: set[str] = set()


def install(registry) -> None:
    global _tmp_ratio_gauge, _janitor_items_gauge, _janitor_bytes_gauge
    global _session_space_fallback_gauge, _session_high_usage_gauge, _session_unavailable_gauge
    global _node_ratio_gauge, _node_janitor_items_gauge, _node_janitor_bytes_gauge
    global _node_session_space_fallback_gauge, _node_session_high_usage_gauge
    global _node_session_unavailable_gauge
    if _tmp_ratio_gauge is not None:
        return
    _tmp_ratio_gauge = Gauge(
        "grape_tmpfs_used_ratio",
        "tmpfs usage ratio of the node temporary mount (0~1), sampled at scrape time.",
        ["mount"], registry=registry)
    _janitor_items_gauge = Gauge(
        "grape_tmp_janitor_removed_items_total",
        "Cumulative number of /tmp task-derived residual entries removed by the janitor.",
        registry=registry)
    _janitor_bytes_gauge = Gauge(
        "grape_tmp_janitor_removed_bytes_total",
        "Cumulative bytes freed by the /tmp task-derived residual janitor.",
        registry=registry)
    _session_space_fallback_gauge = Gauge(
        "grape_session_tmpdir_space_fallback_total",
        "Cumulative session temp-dir candidates rejected by the remaining-space preflight.",
        registry=registry)
    _session_high_usage_gauge = Gauge(
        "grape_session_tmpdir_high_usage_total",
        "Cumulative session temp-dir space preflights that found usage at/above the "
        "configured high-water threshold.",
        registry=registry)
    _session_unavailable_gauge = Gauge(
        "grape_session_tmpdir_unavailable_total",
        "Cumulative task starts blocked because no session temp-dir candidate was usable.",
        registry=registry)
    _node_ratio_gauge = Gauge(
        "grape_node_tmp_used_ratio",
        "tmp mount usage ratio (0~1) reported by a worker node heartbeat.",
        ["host"], registry=registry)
    _node_janitor_items_gauge = Gauge(
        "grape_node_tmp_janitor_removed_items_total",
        "Cumulative /tmp residual entries removed by the janitor on a worker node "
        "(reported by heartbeat).",
        ["host"], registry=registry)
    _node_janitor_bytes_gauge = Gauge(
        "grape_node_tmp_janitor_removed_bytes_total",
        "Cumulative bytes freed by the /tmp residual janitor on a worker node "
        "(reported by heartbeat).",
        ["host"], registry=registry)
    _node_session_space_fallback_gauge = Gauge(
        "grape_node_session_tmpdir_space_fallback_total",
        "Cumulative session temp-dir candidates rejected by the remaining-space preflight "
        "on a worker node (reported by heartbeat).",
        ["host"], registry=registry)
    _node_session_high_usage_gauge = Gauge(
        "grape_node_session_tmpdir_high_usage_total",
        "Cumulative session temp-dir space preflights that found usage at/above the "
        "configured high-water threshold on a worker node (reported by heartbeat).",
        ["host"], registry=registry)
    _node_session_unavailable_gauge = Gauge(
        "grape_node_session_tmpdir_unavailable_total",
        "Cumulative task starts blocked because no session temp-dir candidate was usable "
        "on a worker node (reported by heartbeat).",
        ["host"], registry=registry)


def tmp_mount() -> str:
    return (os.environ.get("GRAPE_TMP_MOUNT") or "/tmp").strip() or "/tmp"


def collect_tmp_usage() -> None:
    if _tmp_ratio_gauge is None:
        return
    try:
        mount = tmp_mount()
        try:
            usage = shutil.disk_usage(mount)
            if usage.total > 0:
                _tmp_ratio_gauge.labels(mount=mount).set(usage.used / usage.total)
        except Exception:
            pass
        try:
            from src.domains.runtime.engine.cleanup import tmp_janitor_metrics_snapshot
            snap = tmp_janitor_metrics_snapshot()
            _janitor_items_gauge.set(int(snap.get("tmp_janitor_removed_items_total", 0)))
            _janitor_bytes_gauge.set(float(snap.get("tmp_janitor_removed_bytes_total", 0.0)))
            if _session_space_fallback_gauge is not None:
                _session_space_fallback_gauge.set(
                    int(snap.get("session_tmpdir_space_fallback_total", 0)))
            if _session_high_usage_gauge is not None:
                _session_high_usage_gauge.set(
                    int(snap.get("session_tmpdir_high_usage_total", 0)))
            if _session_unavailable_gauge is not None:
                _session_unavailable_gauge.set(
                    int(snap.get("session_tmpdir_unavailable_total", 0)))
        except Exception:
            pass
        _collect_node_tmp_metrics()
    except Exception:
        return


def _drop_node_series(host: str) -> None:
    _drop_node_series_shared(
        (_node_ratio_gauge, _node_janitor_items_gauge, _node_janitor_bytes_gauge,
         _node_session_space_fallback_gauge, _node_session_high_usage_gauge,
         _node_session_unavailable_gauge),
        host)


def _collect_node_tmp_metrics() -> None:
    global _exported_node_hosts
    if _node_ratio_gauge is None or _node_janitor_items_gauge is None \
            or _node_janitor_bytes_gauge is None \
            or _node_session_space_fallback_gauge is None \
            or _node_session_high_usage_gauge is None \
            or _node_session_unavailable_gauge is None:
        return
    try:
        from src.domains.runtime import public as _rt_public
        rows = _rt_public.read_all_any("runtime_credentials_tmp_rows")
    except Exception:
        return
    best: dict[str, tuple] = {}
    for row in rows or []:
        values = list(row) + [None] * 9
        (device_name, name, tmp_percent, items, freed, last_seen,
         space_fallback, high_usage, unavailable) = values[:9]
        host = str(device_name or name or "unknown")
        if _last_seen_stale(last_seen):
            continue
        try:
            rank = float(tmp_percent or 0)
        except (TypeError, ValueError):
            rank = 0.0
        current = best.get(host)
        if current is None or rank > current[0]:
            best[host] = (rank, items, freed, space_fallback, high_usage, unavailable)
    for host in _exported_node_hosts - set(best):
        _drop_node_series(host)
    for host, (_percent, items, freed, space_fallback,
               high_usage, unavailable) in best.items():
        ratio = min(max(float(_percent or 0) / 100.0, 0.0), 1.0)
        _node_ratio_gauge.labels(host=host).set(ratio)
        _node_janitor_items_gauge.labels(host=host).set(float(items or 0))
        _node_janitor_bytes_gauge.labels(host=host).set(float(freed or 0))
        _node_session_space_fallback_gauge.labels(host=host).set(
            float(space_fallback or 0))
        _node_session_high_usage_gauge.labels(host=host).set(float(high_usage or 0))
        _node_session_unavailable_gauge.labels(host=host).set(float(unavailable or 0))
    _exported_node_hosts = set(best)
