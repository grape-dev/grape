"""pending_self_report 活跃窗：任务侧与事件侧共用的唯一一份定义。

背景（Issue #1071）：主控重启时 `terminate_active_agents` 把仍在执行的 REMOTE 任务置
`pending_self_report`，任务不再是 queued/dispatched/running。两层 sweeper 都要判「这条
任务是不是还在写执行流」：

- 任务侧 `scheduler._sweep_pending_self_report_timeouts`：活跃流豁免，命中则不判超时；
- 事件侧 `cleanup.sweep_stuck_events_once`：pending_self_report 任务活跃时事件不判 failed。

两处曾经各写一份 600（一处字面量、一处 env 可覆盖）——运维调 env 后两侧判据分叉，
正是「任务被判死、事件还 running」的复现路径。这里收敛为单一来源。

数值来源：600s 与 sweeper 扫描周期（60s）量级匹配，避免无限豁免；真沉默任务最多延迟
一轮被判死。见 docs/issue-1071/spec.md。
"""
import os

from src.kernel.config import log

_DEFAULT_PENDING_STREAM_ACTIVE_WINDOW_SECONDS = 600


def _env_int(name: str, default: int) -> int:
    """读整型 env；空值/非数字/非正数一律回落默认并告警，避免 import 期抛错打挂进程。"""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(float(str(raw).strip()))
    except Exception:
        log.warning(f"{name}={raw!r} 不是合法整数，回落默认 {default}")
        return default
    if value <= 0:
        log.warning(f"{name}={value} 非正数，回落默认 {default}")
        return default
    return value


PENDING_STREAM_ACTIVE_WINDOW_SECONDS = _env_int(
    "PENDING_STREAM_ACTIVE_WINDOW_SECONDS", _DEFAULT_PENDING_STREAM_ACTIVE_WINDOW_SECONDS)

# 兼容既有引用（模块内旧名 / 用例断言）——值同源，不再各自定义。
_PENDING_STREAM_ACTIVE_WINDOW_SECONDS = PENDING_STREAM_ACTIVE_WINDOW_SECONDS


# ===================== Issue #4902：心跳 + 无进展双判据 =====================
#
# 背景：只看心跳（或只看静默时长）都会漏判——进程仍心跳但业务步骤原地打转、
# 或执行流偶发一条消息但核心步骤无推进。终态语义要求把两类信号都算进 stall：
# 任一判据超窗即 ``stalled``，事件不得再以 completed/exit_code=0 静默收口。

# B2 数值来源（架构守护整改 2026-11-28）：600s 是策略上界而非实测值——须同时
# 大于心跳周期与最慢合法静默窗口（健康探针默认 60s 级），并小于任务级超时预算。
# <undecided: 需要 stalled 事件时长的生产分布（p95/p99）来替换为实测档位；
# 待决策清单见本 PR Pending decisions，复核人签署前保持策略上界>
_DEFAULT_HEARTBEAT_STALL_SECONDS = 600
# 同上：与心跳窗口同值以保持「任一信号超窗即 stalled」的对称判定（见上注释）。
_DEFAULT_PROGRESS_STALL_SECONDS = 600


def heartbeat_stall_window_seconds() -> int:
    return _env_int("LIVENESS_HEARTBEAT_STALL_SECONDS",
                    _DEFAULT_HEARTBEAT_STALL_SECONDS)


def progress_stall_window_seconds() -> int:
    return _env_int("LIVENESS_PROGRESS_STALL_SECONDS",
                    _DEFAULT_PROGRESS_STALL_SECONDS)


def stall_verdict(*, now_epoch, last_heartbeat_epoch=None, last_progress_epoch=None,
                  heartbeat_window=None, progress_window=None,
                  permission_blocked=False, terminal=False) -> dict:
    """双判据 stall 判定（纯函数，供 sweeper / 聚合读侧复用）。

    判据：
    - 心跳缺失：now - last_heartbeat ≥ heartbeat_window；
    - 无进展：now - last_progress ≥ progress_window（心跳在但业务无推进）。

    任一命中 → stalled。``permission_blocked`` 优先归 ``blocked_permission``；
    已终态（terminal）不判 stalled（终态完成后不再需要活性判定）。
    时间戳缺失（None）按「无法证明活跃」处理：仅另一判据有值时才据此判 stall，
    两值都缺失返回 unknown（不猜测）。
    """
    from src.domains.runtime.engine.finish_reason import (
        FINISH_STALLED, FINISH_BLOCKED_PERMISSION,
    )
    hb_win = float(heartbeat_window if heartbeat_window is not None
                   else heartbeat_stall_window_seconds())
    pg_win = float(progress_window if progress_window is not None
                   else progress_stall_window_seconds())
    out = {"stalled": False, "finish_reason": "", "terminal": bool(terminal),
           "stall_reason": "", "heartbeat_age": None, "progress_age": None}
    if terminal:
        return out

    now = float(now_epoch)
    hb_age = None if last_heartbeat_epoch is None else max(0.0, now - float(last_heartbeat_epoch))
    pg_age = None if last_progress_epoch is None else max(0.0, now - float(last_progress_epoch))
    out["heartbeat_age"] = hb_age
    out["progress_age"] = pg_age

    reasons = []
    if hb_age is None and pg_age is None:
        out["stall_reason"] = "unknown"
        return out
    if hb_age is not None and hb_age >= hb_win:
        reasons.append("heartbeat_missing")
    if pg_age is not None and pg_age >= pg_win:
        reasons.append("no_progress")
    if not reasons:
        return out

    out["stalled"] = True
    out["stall_reason"] = "+".join(reasons)
    out["finish_reason"] = (FINISH_BLOCKED_PERMISSION if permission_blocked
                            else FINISH_STALLED)
    return out
