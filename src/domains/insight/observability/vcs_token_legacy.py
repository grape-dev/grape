from __future__ import annotations

import logging

try:
    from prometheus_client import Gauge
except Exception:
    from src.domains.insight.observability import Gauge

from src.domains.insight.observability.node_series import (
    last_seen_stale as _last_seen_stale,
)

log = logging.getLogger("devops-bot")

METRIC = "grape_node_vcs_legacy_auth_failures_total"
STATUSES = ("401", "403")

_gauge = None
_exported_hosts: set[str] = set()


def install(registry) -> None:
    global _gauge
    if _gauge is not None:
        return
    _gauge = Gauge(
        METRIC,
        "Legacy-env VCS credential 401/403 failures on a worker node "
        "(reported by heartbeat; Issue #7455).",
        ["host", "status"], registry=registry)


def _drop_host(host: str) -> None:
    if _gauge is None:
        return
    _remove = getattr(_gauge, "remove", None)
    if _remove is None:
        return
    for status in STATUSES:
        try:
            _remove(host, status)
        except Exception as e:
            log.debug(f"vcs legacy auth series drop skipped host={host}: {e}")


def _to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def collect_vcs_legacy_auth_metrics() -> None:
    global _exported_hosts
    if _gauge is None:
        return
    try:
        from src.domains.runtime import public as _rt_public
        rows = _rt_public.read_all_any("runtime_credentials_vcs_legacy_auth_rows")
    except Exception as e:
        log.debug(f"vcs legacy auth sample skipped: {e}")
        return
    best: dict[str, tuple] = {}
    for row in rows or []:
        values = list(row) + [None] * 2
        device_name, name, c401, c403 = values[:4]
        last_seen = values[4] if len(values) > 4 else None
        host = str(device_name or name or "unknown")
        if _last_seen_stale(last_seen):
            continue
        counts = (_to_int(c401), _to_int(c403))
        current = best.get(host)
        if current is None or counts[0] > current[0]:
            best[host] = counts
    for host in _exported_hosts - set(best):
        _drop_host(host)
    for host, counts in best.items():
        for status, value in zip(STATUSES, counts):
            try:
                _gauge.labels(host=host, status=status).set(value)
            except Exception as e:
                log.debug(f"vcs legacy auth gauge set skipped host={host}: {e}")
    _exported_hosts = set(best)
