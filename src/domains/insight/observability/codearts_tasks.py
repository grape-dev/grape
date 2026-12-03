"""Issue #5370（PR #2879 第 4 轮复审 F1）：codearts per-task 数据目录残留指标。

背景：per-task 数据目录（``/var/cache/codearts-tasks/<task>/cli-data``）正常由任务
dispose 删除，kill/重启/超时路径不触发 → 残留累积；per-task 目录真正生效后会写
opencode.db/日志/checkpoint，单任务可达数百 MB。原实现用 prometheus_client Gauge
在 worker 进程内 set——但 worker 最小依赖不含 ``prometheus_client``（Issue #2923），
远端 agent 进程也**没有** ``/metrics`` 端点，指标在真实拓扑永不暴露，
``GrapeCodeartsTasksResidualHigh`` 告警永不触发。

修复（同 Issue #4445 tmp janitor 通路）：worker 每轮 sweeper 扫描后经心跳把最近扫描值
（残留目录数/字节数）上报，服务端落 ``runtime_credentials``（迁移 202612030001），
控制面在 ``on_metrics_scrape`` 拉取时按 host 采样并转成节点序列。本模块两条通路：

1. 控制面进程本机（scrape 时读进程内 ``codearts_tasks_metrics_snapshot``）：
   - ``grape_codearts_tasks_residual_dirs``            本进程最近一轮残留目录数
   - ``grape_codearts_tasks_residual_bytes``           本进程最近一轮残留字节数
2. worker 节点（心跳落库后按 host 采样，同 #3773 ``grape_acp_state_db_*`` / #4445
   ``grape_node_tmp_*``）：
   - ``grape_node_codearts_tasks_residual_dirs{host}``  节点残留目录数
   - ``grape_node_codearts_tasks_residual_bytes{host}`` 节点残留字节数

``install(registry)`` 与 kernel metrics / tmp_usage 同模式，由 observability.__init__
注册；worker 包无 prometheus_client 时 Gauge 为 no-op 桩。采样路径所有异常吞掉，
埋点绝不拖垮 /metrics。
"""
from __future__ import annotations

try:
    from prometheus_client import Gauge
except Exception:  # pragma: no cover - worker 包路径
    from src.domains.insight.observability import Gauge  # noqa: F401  (no-op 桩)

# 节点序列的时效判定与摘除逻辑收敛在 observability.node_series（单一真源；
# 第 5 轮 QA CS1-14/CS1-20：不再跨模块私用 tmp_usage 的实现）。
from src.domains.insight.observability.node_series import (
    drop_node_series as _drop_node_series_shared,
    last_seen_stale as _last_seen_stale,
)

_local_dirs_gauge = None
_local_bytes_gauge = None
_node_dirs_gauge = None
_node_bytes_gauge = None
# 上一轮成功导出过的 host 集合（口径同 tmp_usage）：本轮消失/失联的 host 必须 remove()
# 掉已导出的 labeled child，否则最后读数会一直暴露到进程重启（QA 第三轮 Required 教训）。
_exported_node_hosts: set[str] = set()


def install(registry) -> None:
    """把 4 个 gauge 注册进指定 registry（observability.__init__ 调用，幂等）。"""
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
    """拉取时采样入口：刷新本机 + 各 worker 节点的 codearts 残留量。异常一律吞掉。"""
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
    """摘掉某 host 的节点序列（实现收敛在 observability.node_series）。"""
    _drop_node_series_shared((_node_dirs_gauge, _node_bytes_gauge), host)


def _collect_node_metrics() -> None:
    """按 host 采样 worker 心跳上报的 codearts 残留量（口径同 tmp_usage 节点通路）。"""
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
