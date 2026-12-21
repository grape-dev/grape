"""Issue #7455 R5：worker 节点 legacy_env 通道 401/403 指标。

背景：VCS token 三态灰度（legacy → dual → short）的进入判据按凭据通道统计
``grape_vcs_token_auth_failures_total``。``cli_session`` / ``askpass_short`` 在控制面
git 代理记录，可直接暴露在 /metrics；``legacy_env`` 由 worker 直连上游 git 时记录，
而 worker 最小依赖不含 prometheus_client、也没有 /metrics 端点，``install()`` 未被调用
时 ``record_auth_failure`` 是静默 no-op —— legacy 24h 基线因此永远采集不到。

通路（同 #4445 tmp janitor / #5370 codearts 残留 / #6887 proc orphan）：worker 把
kernel 进程内累计量随 ``/api/runtime/heartbeat`` 上报，落 ``runtime_credentials``
（迁移 202612180001），控制面在 ``on_metrics_scrape`` 拉取时按 host 采样转成节点序列：

    grape_node_vcs_legacy_auth_failures_total{host, status}

``install(registry)`` 与 kernel metrics / tmp_usage 同模式，由 observability.__init__
注册；worker 包无 prometheus_client 时 Gauge 为 no-op 桩。采样路径所有异常吞掉，埋点
绝不拖垮 /metrics。时效判定收敛在 observability.node_series（单一真源）。
"""
from __future__ import annotations

import logging

try:
    from prometheus_client import Gauge
except Exception:  # pragma: no cover - worker 包路径
    from src.domains.insight.observability import Gauge  # noqa: F401  (no-op 桩)

from src.domains.insight.observability.node_series import (
    last_seen_stale as _last_seen_stale,
)

log = logging.getLogger("devops-bot")

METRIC = "grape_node_vcs_legacy_auth_failures_total"
STATUSES = ("401", "403")

_gauge = None
# 上一轮成功导出过的 host：本轮消失/失联的 host 必须摘掉已导出的 labeled child，
# 否则最后读数会一直暴露到进程重启（口径同 tmp_usage / codearts_tasks）。
_exported_hosts: set[str] = set()


def install(registry) -> None:
    """把节点 gauge 注册进指定 registry（observability.__init__ 调用，幂等）。"""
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
        except Exception as e:  # noqa: BLE001 - series may already be gone (no-op stub)
            log.debug(f"vcs legacy auth series drop skipped host={host}: {e}")


def _to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def collect_vcs_legacy_auth_metrics() -> None:
    """拉取时采样入口：按 host 刷新 legacy_env 401/403 累计量。异常一律吞掉。"""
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
        # 同一 host 多行（控制面进程的 0 值行 + worker 上报行）→ 取 401 计数最大者。
        current = best.get(host)
        if current is None or counts[0] > current[0]:
            best[host] = counts
    for host in _exported_hosts - set(best):
        _drop_host(host)
    for host, counts in best.items():
        for status, value in zip(STATUSES, counts):
            try:
                _gauge.labels(host=host, status=status).set(value)
            except Exception as e:  # noqa: BLE001 - sample must never fail the scrape
                log.debug(f"vcs legacy auth gauge set skipped host={host}: {e}")
    _exported_hosts = set(best)
