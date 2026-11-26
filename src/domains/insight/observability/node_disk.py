"""Issue #4374：worker 节点根分区容量指标（拉取时采样，无新链路）。

背景：生产两台 worker 根分区 0 字节可用 ≥24h 仍被正常 claim，任务实测 ENOSPC
失败，而 /metrics 与告警中心都没有任何节点级磁盘序列 —— 「看不见」导致静默降级。

本模块沿用 ``process_memory.py`` 的安装/采样范式：
- ``install(registry)`` 注册 gauge，由 ``observability.__init__`` 调用；
- ``on_metrics_scrape`` 拉取时调用 ``collect_node_disk()`` 刷新；
- 数据源只有一个：``runtime_public.disk_sampler_snapshot_any()``（运行域具名查询），
  不在这里直连 runtime_credentials，避免跨域 SQL 分叉。

指标（label: host, runtime_id, stale）：
- ``grape_runtime_disk_avail_bytes``     根分区可用字节
- ``grape_runtime_disk_total_bytes``     根分区总量
- ``grape_runtime_disk_used_percent``    已用百分比（volume 口径，0-100）
- ``grape_runtime_disk_inode_avail``     inode 余量（POSIX；Windows 为 0=未知）

陈旧语义：``disk_reported_at`` 超过 ``RUNTIME_DISK_REPORT_STALE_SECONDS``（默认
120s）或本轮缺失 → ``stale="1"`` 且数值归零，**不保留旧值伪装健康**；消失的
runtime 同样显式归零（对齐 BusinessSampler 的 ``_apply_source_gauges`` 教训）。
"""
import os
import threading
import time
from datetime import datetime, timezone

try:
    from prometheus_client import Gauge
except Exception:  # pragma: no cover - worker 包路径
    from src.domains.insight.observability import Gauge  # noqa: F401  (no-op 桩)

DEFAULT_STALE_SECONDS = 120.0

_gauges = None
_sampling_lock = threading.Lock()
# 本轮/历史出现过的 (host, runtime_id)：消失后仍要写一次 stale=1 归零
_known_keys: set = set()


def stale_seconds() -> float:
    """上报陈旧窗口（env ``RUNTIME_DISK_REPORT_STALE_SECONDS``，默认 120s）。"""
    raw = (os.environ.get("RUNTIME_DISK_REPORT_STALE_SECONDS") or "").strip()
    try:
        return max(1.0, float(raw)) if raw else DEFAULT_STALE_SECONDS
    except ValueError:
        return DEFAULT_STALE_SECONDS


def install(registry) -> None:
    """把 4 个 gauge 注册进指定 registry（幂等）。"""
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
    """把运行域快照行归一为 gauge 值（纯函数，供指标与告警共用）。

    返回每项 ``{"host","runtime_id","stale","avail","total","used_percent",
    "inode_avail"}``。缺可用字节/总量视为「无数据」→ stale=1（不把 None 当 0 字节
    判成满盘）。
    """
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
        # 脏类型（BIGINT 被写成字符串/null 混排）必须在此归一：只靠调用方 try 兜底
        # 会让单行脏数据把整批采样打断（QA #2259 Nit）。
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
    """拉取时采样：刷新 4 个 gauge；任何异常吞掉，绝不拖垮 /metrics。"""
    if _gauges is None:
        return
    try:
        with _sampling_lock:
            evaluated = evaluate_rows(_snapshot_rows() if rows is None else rows, now=now)
            current = {(r["host"], r["runtime_id"]): r for r in evaluated}
            _known_keys.update(current)
            # QA #2259 Optional：_known_keys 原先只增不减——凭据吊销/删除后该 key 仍
            # 每轮写 4 个 gauge × 2 个 stale 变体，序列数随时间单调增长。本轮消失的
            # key 先按既有语义写一次 stale=1 归零（不保留旧值伪装健康），随后移出集合；
            # 节点重新上报时由上面的 update 重新纳入，不丢序列。
            retired: set = set()
            for key in list(_known_keys):
                item = current.get(key)
                if item is None:
                    retired.add(key)
                host, rid = key
                for stale_variant in (0, 1):
                    if item is not None and item["stale"] == stale_variant:
                        # stale=1 不暴露旧容量（旧值会伪装成健康/满盘事实）
                        avail = item["avail"] if stale_variant == 0 else 0
                        total = item["total"] if stale_variant == 0 else 0
                        used = item["used_percent"] if stale_variant == 0 else 0
                        inode = item["inode_avail"] if stale_variant == 0 else 0
                        _set_series(_gauges["avail"], host, rid, stale_variant, avail)
                        _set_series(_gauges["total"], host, rid, stale_variant, total)
                        _set_series(_gauges["used_percent"], host, rid, stale_variant, used)
                        _set_series(_gauges["inode_avail"], host, rid, stale_variant, inode)
                    else:
                        # 消失/切换 stale 变体：显式归零，避免 gauge 保留旧值
                        _set_series(_gauges["avail"], host, rid, stale_variant, 0)
                        _set_series(_gauges["total"], host, rid, stale_variant, 0)
                        _set_series(_gauges["used_percent"], host, rid, stale_variant, 0)
                        _set_series(_gauges["inode_avail"], host, rid, stale_variant, 0)
            _known_keys.difference_update(retired)
    except Exception:
        return


def max_used_percent(rows=None, now: float | None = None) -> float | None:
    """平台告警求值输入：非陈旧节点中的最大已用百分比；无数据返回 None。

    None 表示「没有可信水位」→ 告警条件不命中（未知不告警），而不是拿 0 伪装健康
    或拿旧值制造假警报。
    """
    evaluated = evaluate_rows(_snapshot_rows() if rows is None else rows, now=now)
    values = [r["used_percent"] for r in evaluated if not r["stale"] and r["total"] > 0]
    return max(values) if values else None


def reset_known_keys() -> None:
    """测试复位：清空历史 key 集合。"""
    with _sampling_lock:
        _known_keys.clear()