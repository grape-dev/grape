"""Issue #6887（PR #3848 架构守护 A13）：进程 orphan 巡检计数指标。

背景：sweeper 的进程 orphan 巡检默认 ``on``，每台 worker 都在工作区内做破坏性回收
（SIGTERM → 宽限 → SIGKILL）；唯一的观测量原本只写进程日志，多节点拓扑下无法聚合、
无法设阈值告警，判据失准只能逐节点翻日志。

通路（同 #4445 tmp janitor / #5370 codearts 残留）：worker 每轮巡检后经心跳把最近一轮
计数上报，服务端落 ``runtime_credentials``（迁移 202612160006），控制面在
``on_metrics_scrape`` 拉取时按 host 采样转成节点序列。本模块两条通路：

1. 控制面进程本机（scrape 时读进程内 ``proc_orphan_metrics_snapshot``）：
   - ``grape_proc_orphan_removed_total``   本进程最近一轮回收的进程数
   - ``grape_proc_orphan_kept_total``      本进程最近一轮保留的进程数
   - ``grape_proc_orphan_escalated_total`` 本进程最近一轮升级 SIGKILL 的进程数
   - ``grape_proc_orphan_failed_total``    本进程最近一轮信号发送失败的进程数
2. worker 节点（心跳落库后按 host 采样，同 #3773/#4445/#5370）：
   - ``grape_node_proc_orphan_removed_total{host}``
   - ``grape_node_proc_orphan_kept_total{host}``
   - ``grape_node_proc_orphan_escalated_total{host}``
   - ``grape_node_proc_orphan_failed_total{host}``

``install(registry)`` 与 kernel metrics / tmp_usage 同模式，由 observability.__init__
注册；worker 包无 prometheus_client 时 Gauge 为 no-op 桩。采样路径所有异常吞掉，埋点绝不
拖垮 /metrics。时效判定与摘序列收敛在 observability.node_series（单一真源）。
"""
from __future__ import annotations

import logging

try:
    from prometheus_client import Gauge
except Exception:  # pragma: no cover - worker 包路径
    from src.domains.insight.observability import Gauge  # noqa: F401  (no-op 桩)

from src.domains.insight.observability.node_series import (
    drop_node_series as _drop_node_series_shared,
    last_seen_stale as _last_seen_stale,
)

log = logging.getLogger("devops-bot")

_SNAPSHOT_FIELDS = ("proc_orphan_removed_total", "proc_orphan_kept_total",
                    "proc_orphan_escalated_total", "proc_orphan_failed_total")

_local_gauges: dict = {}
_node_gauges: dict = {}
# 上一轮成功导出过的 host 集合：本轮消失/失联的 host 必须 remove() 掉已导出的
# labeled child，否则最后读数会一直暴露到进程重启（同 tmp_usage / codearts_tasks）。
_exported_node_hosts: set[str] = set()


def install(registry) -> None:
    """把 8 个 gauge 注册进指定 registry（observability.__init__ 调用，幂等）。"""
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
    """拉取时采样入口：刷新本机 + 各 worker 节点的巡检计数。异常一律吞掉。"""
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
    """摘掉某 host 的节点序列（实现收敛在 observability.node_series）。"""
    _drop_node_series_shared(tuple(_node_gauges.values()), host)


def _collect_node_metrics() -> None:
    """按 host 采样 worker 心跳上报的巡检计数（口径同 tmp_usage / codearts_tasks）。"""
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
        # 同一 host 多行（控制面进程的 0 值行 + worker 上报行）→ 取 removed 最大者。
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
