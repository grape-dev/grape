"""Issue #4809：终态回执核验与云沙箱孤儿判据（纯函数，零依赖）。

放在 kernel 层，供 worker 收尾路径（client）、对账 sweeper（cleanup/runtime）与
public 活性判据共用，避免判定逻辑多处复制（与 ``sandbox_status_metrics`` 同口径：
kernel 不 import domains）。

两条判据：
- ``terminal_ack_ok``：HTTP 2xx 还不够，必须业务体确认落地才算 ack。一次「200 但
  status=error / 业务未写入」被当成成功正是本单 silent timeout 后终态静默丢失的根因。
- ``sandbox_orphan_reason``：**双条件**孤儿（状态错位 + last_activity 超阈值），
  真实在跑任务（task 非终态）一律豁免——对齐 Issue #4371 反向误判风险。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

from src.kernel.sandbox_states import LIVE_SANDBOX_STATES
from src.kernel.task_states import TERMINAL_TASK_STATUSES

# 任务态词表由 kernel ``task_states`` 派生——两侧共用同一份，
# 内核新增状态（如 ``blocked``）时孤儿判定同步生效，不会静默落空分支（REQ-D14）。
TERMINAL_TASK_STATES = frozenset(TERMINAL_TASK_STATUSES)

# 「任务仍活、worker 可能已死」的判死集合，同时是 desync 收敛的写入集合。
# 只取已派发/在跑的任务：``queued``（#4888 回队、runtime_id=0 待重新认领）与
# ``pending_self_report``（主控重启后等 worker 自报，工作区仍在使用）不在此集合。
# 调度侧对 ``pending_self_report`` 一律不判死（超时由
# ``_sweep_pending_self_report_timeouts`` 收口），按它杀箱只会得到「箱被杀、任务不动」，
# 把仍在自报的任务环境销毁（REQ-D14：派生全集 ≠ 该判定适用的状态集）。
DESYNC_TASK_STATES = frozenset({"dispatched", "running"})
LIVE_TASK_STATES = DESYNC_TASK_STATES

# 业务体里代表「已落地」的 status 取值（含老服务端通用 ok）
_ACK_STATUSES = frozenset({"ok", "completed", "failed"})

# 孤儿窗口单一来源：kernel 判据与 sweeper 都读这里，避免 1800 在两处漂移。
# 来源：明确业务要求（`docs/issue-4809/spec.md` 验收「无存活 >30 分钟无进展的 running 行」，
# 30 分钟即默认 900s 周期的 2 倍，保证连续两轮无续租才判孤儿）。
# 缺省值与扫描周期同源派生：读同一个 ``SWEEPER_INTERVAL_SECONDS`` env（``cleanup._SWEEP_INTERVAL``
# 的注入源，kernel 不 import domains），窗口 = 2 × 周期。运维把周期调大（如 ≥1800）时窗口
# 跟着抬高，续租间隔不会反超判死窗口——否则真实在跑的箱会被误回收（#4371 反向误判，
# REQ-D14：两处独立常量无派生/校验即是该事故形态）。显式 ``CLOUD_SANDBOX_ORPHAN_WINDOW_S``
# 仍最高优先；它与派生值都小于下限时取下限。

# 窗口下限：只挡住「窗口配到分钟级以下」的误配；真实阈值由 ``orphan_window_s()`` 的
# 派生链承担（周期 env → 2 × 周期 → 显式窗口覆盖），``DEFAULT_ORPHAN_WINDOW_S`` 仅为
# 派生链最深一档的回退值。
# <undecided: 需要沙箱续租间隔与抖动分布实测>（INSUFFICIENT DATA TO VERIFY，登记于
# docs/issue-4809/plan.md 待决策清单）。
ORPHAN_WINDOW_MIN_S = 60

_SWEEPER_INTERVAL_ENV = "SWEEPER_INTERVAL_SECONDS"
_DEFAULT_SWEEPER_INTERVAL_S = 900
DEFAULT_ORPHAN_WINDOW_S = 2 * _DEFAULT_SWEEPER_INTERVAL_S


def _derived_orphan_window_s() -> int:
    """由扫描周期 env 派生的窗口缺省（2 × 周期）；env 缺失/非法回退 1800。"""
    try:
        _iv = int(os.environ.get(_SWEEPER_INTERVAL_ENV, "")
                  or _DEFAULT_SWEEPER_INTERVAL_S)
    except (TypeError, ValueError):
        _iv = _DEFAULT_SWEEPER_INTERVAL_S
    return max(_DEFAULT_SWEEPER_INTERVAL_S, 2 * _iv)


def orphan_window_s() -> int:
    """孤儿时序窗口（秒）。

    优先级：``CLOUD_SANDBOX_ORPHAN_WINDOW_S`` 显式覆盖 > 由 ``SWEEPER_INTERVAL_SECONDS``
    派生（2 × 周期，与扫描节拍同源）> 固定 1800；三者都不低于 ``ORPHAN_WINDOW_MIN_S``。
    """
    _default = _derived_orphan_window_s()
    try:
        return max(ORPHAN_WINDOW_MIN_S,
                   int(os.environ.get("CLOUD_SANDBOX_ORPHAN_WINDOW_S",
                                      str(_default))))
    except (TypeError, ValueError):
        return max(ORPHAN_WINDOW_MIN_S, _default)


# 终态行（killed/lost/kill_failed）的扫描时间下界：这些行无删除路径、随任务量单调累积，
# 不加下界时 LIMIT 窗口会被历史行占满（最老的目标行被挤出窗口）。
# 下界只影响「往回看多久」，不影响新鲜行入窗：killed/lost 行的 last_refresh_at 是箱进入
# 终态的时刻，超过下界仍无人收敛的任务已由任务侧 sweeper 兜底，无需本 sweeper 再看。
# <undecided: 需要 killed/lost 终态行的保留/归档量与单轮扫描耗时实测>
# （INSUFFICIENT DATA TO VERIFY，登记于 docs/issue-4809/plan.md 待决策清单）。
DEFAULT_TERMINAL_LOOKBACK_S = 86400

# 下界自身的下限：<undecided: 需要终态行扫描耗时与新鲜行入窗延迟实测>（同上待决策清单）。
TERMINAL_LOOKBACK_MIN_S = 600


def terminal_lookback_s() -> int:
    """终态行扫描下界（秒）：env ``CLOUD_SANDBOX_ORPHAN_LOOKBACK_S`` 覆盖，不低于 ``TERMINAL_LOOKBACK_MIN_S``。"""
    try:
        return max(TERMINAL_LOOKBACK_MIN_S,
                   int(os.environ.get("CLOUD_SANDBOX_ORPHAN_LOOKBACK_S",
                                       str(DEFAULT_TERMINAL_LOOKBACK_S))))
    except (TypeError, ValueError):
        return DEFAULT_TERMINAL_LOOKBACK_S


def terminal_ack_ok(data) -> bool:
    """终态上报回执核验：只有确认落地才返回 True。

    判据与上报的是 complete 还是 fail 无关——回执体只说明「服务端是否落地了这次上报」。

    - ``None``：网络错误 / 重试耗尽（未落地）→ False；
    - 非 dict：异常体 → False；
    - ``{}``：HTTP 2xx 空体/204（老服务端）→ True（2xx 即落地）；
    - ``{"status": ...}``：status 属于 {ok, completed, failed} 才 True；
      200 但 ``status=error``（端点写库异常）/ ``rejected`` 等一律 False。
    """
    if data is None or not isinstance(data, dict):
        return False
    if not data:
        return True
    status = str(data.get("status") or "").strip().lower()
    if not status:
        # 2xx 但业务体无显式 status → 按 2xx 已落地处理（向后兼容）
        return True
    return status in _ACK_STATUSES


def _parse_iso(value) -> datetime | None:
    txt = str(value or "").strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _refresh_stale(last_refresh_at, now_iso, window_s) -> bool:
    """last_refresh_at 距今是否超过 window_s（空/格式异常一律判陈旧）。"""
    try:
        window = max(1, int(window_s or DEFAULT_ORPHAN_WINDOW_S))
    except (TypeError, ValueError):
        window = DEFAULT_ORPHAN_WINDOW_S
    refresh = _parse_iso(last_refresh_at)
    if refresh is None:
        return True  # 无续租证据 → 视为陈旧（宁可回收，不永久占槽）
    now_dt = _parse_iso(now_iso) or datetime.now(timezone.utc)
    return (now_dt - refresh).total_seconds() >= window


def sandbox_orphan_reason(*, state, task_status, last_refresh_at, now_iso,
                          window_s: int | None = None) -> str:
    """返回孤儿原因字符串；非孤儿返回空串。

    双条件（缺一不判，防 #4371 误杀）：
    1. 状态错位：沙箱台账仍 open（creating/running），但对应任务**已终态或不存在**；
    2. last_activity 超阈值：``last_refresh_at`` 距 now 超过 ``window_s``。

    ``window_s`` 缺省走 ``orphan_window_s()``（与扫描周期同源派生）；显式传参
    （sweeper 每轮读一次后传入、测试钉住 1800）优先。

    真实在跑任务（task 非终态，含 queued/pending_self_report）**直接豁免**——即使
    last_refresh 陈旧也不在此处杀箱，须先由 task 侧 sweeper 收敛任务状态，下一轮再按
    状态错位回收。
    """
    st = str(state or "").strip().lower()
    if st not in LIVE_SANDBOX_STATES:
        return ""
    task = str(task_status or "").strip().lower()
    terminal = task in TERMINAL_TASK_STATES
    missing = task == ""
    if not (terminal or missing):
        return ""  # 真实在跑（含未知活跃态）→ 豁免
    if not _refresh_stale(last_refresh_at, now_iso,
                          window_s if window_s is not None else orphan_window_s()):
        return ""  # 刚续租，给 worker 自己收尾的窗口
    return f"task_{'terminal' if terminal else 'missing'}+stale_refresh"


def stale_running_orphan_reason(*, task_status, last_refresh_at, last_activity_at,
                                now_iso, window_s: int | None = None) -> str:
    """「任务仍 dispatched/running 但 worker 已死」孤儿判据（silent timeout 卡死兜底）。

    Task #4809 现场：worker 已判失败但终态回报丢失，task 一直 running 且
    ``started_at=null`` → task 侧 sweeper 无法按年龄判定；只能由沙箱侧证据兜底。

    双条件（缺一不判，防 #4371 误杀真实在跑任务）：
    1. 沙箱 ``last_refresh_at`` 超窗口（worker 已停止续租沙箱）——续租环
       ``CloudSandboxBase.refresh`` 每轮把续租时刻回写主控台账，这是活跃信号的生产者；
    2. 任务**最近一次执行消息**（``task_messages``）超窗口（心跳/产出都已停）。

    ``window_s`` 缺省走 ``orphan_window_s()``（与扫描周期同源派生）；显式传参优先。

    真实在跑任务会持续续租沙箱 + 写执行消息，两条都不会超窗，因此豁免。
    判定集合只有 dispatched/running：``pending_self_report`` 等自报态由任务侧
    ``_sweep_pending_self_report_timeouts`` 收口，不在此杀箱。
    """
    task = str(task_status or "").strip().lower()
    if task not in LIVE_TASK_STATES:
        return ""
    _w = window_s if window_s is not None else orphan_window_s()
    if not _refresh_stale(last_refresh_at, now_iso, _w):
        return ""
    if not _refresh_stale(last_activity_at, now_iso, _w):
        return ""
    return "task_running+stale_refresh+stale_activity"
