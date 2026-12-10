"""A2A 出站派发准入（Issue #6407）。

批量交办在单轮内突发大量 handoff 时，下游调度会取消部分任务。本模块按
``(repo_key, issue_id, target_agent)`` 维度维护进程内滑动窗口，把同一单的
目标派发限制在配置上限内；超限的请求由调用方复用持久 queued 通道延后投放，
不新建事件、不落终态失败。

多主控部署时计数按进程隔离，作为保护性阈值而非精确配额（Spec 已声明可近似）。
"""
from __future__ import annotations

import math
import os
import threading
import time
from collections import OrderedDict, deque

# B2 数值五源（架构守护 B2，Issue #6407）：
# 1. Spec：Issue #6407 spec 观测——单轮 308 次派发中 21 次被下游取消（~6.8%），
#    需按 (repo,issue,agent) 维度窗口限流压降取消率。
# 2. 实测：<undecided: 需要单轮突发派发在每个 (repo,issue,agent) 窗口内的
#    峰值命中数实测，以据以定界>
# 3. 推导：按 spec 突发背景（308 派发 / 21 取消）取保守上限，使 6.8% 取消率趋零。
# 4. 默认：50（未定值临时上限，policy bound）。
# 5. 覆盖：环境变量 A2A_DISPATCH_MAX_PER_WINDOW。
DEFAULT_MAX_PER_WINDOW = 50
# 1. Spec：Issue #6407 spec 观测——取消集中在单轮突发窗口内，需足够窗口长度覆盖
#    突发批次以平滑派发。
# 2. 实测：<undecided: 需要突发在窗口内的到达率实测，以确认该窗口长度可把
#    6.8% 取消压到 0>
# 3. 推导：60 秒覆盖典型单轮突发持续时间（spec 观测背景）。
# 4. 默认：60.0（未定值临时上限，秒，policy bound）。
# 5. 覆盖：环境变量 A2A_DISPATCH_WINDOW_SEC。
DEFAULT_WINDOW_SEC = 60.0
# 1. Spec：Issue #6407 spec 观测——超限派发需延后续投，续投间隔过短仍触发取消。
# 2. 实测：<undecided: 需要下游可接受的续投速率实测，以定留 queued 后多快放行
#    不再触发取消>
# 3. 推导：500ms 为保守续投间隔，避免连续突发再次触发下游取消。
# 4. 默认：500（未定值临时上限，毫秒，policy bound）。
# 5. 覆盖：环境变量 A2A_DISPATCH_BATCH_INTERVAL_MS。
DEFAULT_BATCH_INTERVAL_MS = 500


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def admission_config() -> dict:
    """读取准入配置（非法/未设置回退默认值）。"""
    max_per_window = _env_int("A2A_DISPATCH_MAX_PER_WINDOW", DEFAULT_MAX_PER_WINDOW)
    window_sec = _env_float("A2A_DISPATCH_WINDOW_SEC", DEFAULT_WINDOW_SEC)
    batch_interval_ms = _env_int("A2A_DISPATCH_BATCH_INTERVAL_MS",
                                 DEFAULT_BATCH_INTERVAL_MS)
    return {
        "max_per_window": max(1, max_per_window),
        "window_sec": window_sec,
        "batch_interval_ms": max(0, batch_interval_ms),
    }


_LOCK = threading.Lock()
#: key=(repo_key, issue_id, agent) → 窗口内已准入派发的单调时间戳。
# CS4-22：OrderedDict 保插入顺序，插入新键时淘汰最旧 + 清扫过期窗口，
# 防止 _WINDOWS 只增不减（长跑进程大量 (repo,issue,agent) 组合 → 内存泄漏）。
_WINDOWS: OrderedDict[tuple[str, str, str], deque] = OrderedDict()
#: 窗口键上限（同款 pr_resync._BoundedTTLCache 的 max_entries 语义）。
# B2 数值五源（架构守护 B2，Issue #6407）：
# 1. Spec：长驻进程下 (repo,issue,agent) 组合数无上界 → 内存泄漏（CS4-22）。
# 2. 实测：<undecided: 需要单进程常驻 (repo,issue,agent) 键基数峰值测量>
# 3. 推导：与仓内既有 4096 档位一致（pr_resync / 6045 / 6048），暂作临时工作值。
# 4. 默认：4096（未定值临时上限，policy bound）。
# 5. 覆盖：环境变量 A2A_DISPATCH_MAX_WINDOWS。
_DEFAULT_MAX_WINDOWS = 4096


def _max_windows() -> int:
    raw = os.environ.get("A2A_DISPATCH_MAX_WINDOWS")
    if not raw:
        return _DEFAULT_MAX_WINDOWS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_MAX_WINDOWS
    return value if value > 0 else _DEFAULT_MAX_WINDOWS


def _admission_key(repo_key: str, issue_id, agent: str) -> tuple[str, str, str]:
    return (str(repo_key or ""), str(issue_id or ""), str(agent or ""))


def _prune(window: deque, cutoff: float) -> None:
    while window and window[0] <= cutoff:
        window.popleft()


def _evict_stale(now: float, window_sec: float) -> None:
    """CS4-22：清扫所有过期窗口（deque 全空者弹出），限制遍历开销。"""
    if not _WINDOWS:
        return
    cutoff = now - window_sec
    stale = []
    for k, w in _WINDOWS.items():
        _prune(w, cutoff)
        if not w:
            stale.append(k)
    for k in stale:
        _WINDOWS.pop(k, None)


def admit(repo_key: str, issue_id, agent: str, *, now: float | None = None) -> dict:
    """尝试为一次派发准入；返回决策明细（不修改事件状态）。

    ``allowed=True`` 时已把本次派发计入窗口；``allowed=False`` 时给出至少
    ``batch_interval_ms`` 的延后建议（窗口未腾出则按窗口剩余时间）。
    """
    cfg = admission_config()
    limit = cfg["max_per_window"]
    window_sec = cfg["window_sec"]
    batch_interval_ms = cfg["batch_interval_ms"]
    ts = time.monotonic() if now is None else float(now)
    key = _admission_key(repo_key, issue_id, agent)
    cutoff = ts - window_sec
    with _LOCK:
        window = _WINDOWS.get(key)
        if window is None:
            # CS4-22：插入新键前清扫过期窗口 + 上限淘汰最旧键。
            _evict_stale(ts, window_sec)
            while len(_WINDOWS) >= _max_windows():
                _WINDOWS.popitem(last=False)
            window = deque()
            _WINDOWS[key] = window
        _prune(window, cutoff)
        count = len(window)
        if count < limit:
            window.append(ts)
            result = {
                "allowed": True,
                "limit": limit,
                "window_sec": window_sec,
                "batch_interval_ms": batch_interval_ms,
                "count": count + 1,
                "remaining": max(0, limit - count - 1),
                "retry_after_ms": 0,
            }
        else:
            remaining_sec = max(0.0, window_sec - (ts - window[0])) if window else 0.0
            result = {
                "allowed": False,
                "limit": limit,
                "window_sec": window_sec,
                "batch_interval_ms": batch_interval_ms,
                "count": count,
                "remaining": 0,
                "retry_after_ms": max(batch_interval_ms,
                                      int(math.ceil(remaining_sec * 1000))),
            }
        if not window:
            _WINDOWS.pop(key, None)
        return result


def snapshot(repo_key: str, issue_id, agent: str, *, now: float | None = None) -> dict:
    """当前窗口计数快照（供观测/诊断，不改变窗口）。"""
    cfg = admission_config()
    ts = time.monotonic() if now is None else float(now)
    key = _admission_key(repo_key, issue_id, agent)
    with _LOCK:
        window = _WINDOWS.get(key)
        if window is None:
            count = 0
        else:
            _prune(window, ts - cfg["window_sec"])
            count = len(window)
            if not window:
                _WINDOWS.pop(key, None)
    return {"count": count, "limit": cfg["max_per_window"],
            "window_sec": cfg["window_sec"],
            "batch_interval_ms": cfg["batch_interval_ms"]}


def reset() -> None:
    """清空窗口状态（测试用）。"""
    with _LOCK:
        _WINDOWS.clear()


_STATUS_ALIASES = {
    "dispatched": "dispatched",
    "ok": "dispatched",
    "queued": "queued",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "task_cancelled": "cancelled",
    "failed": "failed",
}


def build_summary(items: list[dict], *, window_sec: float = 0,
                  limit: int = 0) -> dict:
    """把逐条派发结果汇总为 dispatched/queued/cancelled/failed 计数（Issue #6407）。"""
    summary = {"dispatched": 0, "queued": 0, "cancelled": 0, "failed": 0}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        bucket = _STATUS_ALIASES.get(str(item.get("status") or "").strip().lower())
        if bucket:
            summary[bucket] += 1
    if limit:
        summary["limit"] = int(limit)
    if window_sec:
        summary["window_sec"] = window_sec
    return summary
