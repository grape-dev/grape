"""Issue #4471：派发 → 认领 → 会话建立 → 任务启动 四时刻时间线（只读派生，无 DDL）。

事故形状（2026-11-26 09:40→10:46Z）：88-sandbox 上 coding 任务 t_7d6938974c7a 创建后
**排队 65.9 分钟**才启动，期间同一 runtime 空闲 63.1 分钟、后建任务先跑；900s 硬超时与
600s 无会话超时都没有触发，events.started_at 与 duration 又是两套时钟 —— 排队段在告警、
事件时长、观测面板三处全部不可见。

本模块只做**读侧派生**（不新增列、不做迁移），把时间线收敛成单一实现，供：

* 观测接口 `GET /api/obs/queue-triage`（runtime.public.queue_triage）；
* 事件详情 `GET /api/events/detail/{seq}`（queue_timeline 字段）；
* 超时扫描 `waiting_claim.sweep_waiting_claim_once` 的判定口径。

口径（每一段都标注来源与是否估算，绝不伪造）：

* ``enqueued_at``      = ``agent_tasks.created_at``（历史行缺失时回退 ``events.started_at``，
  该列在旧实现里就是「派发时刻」）；
* ``queue_baseline_at`` = ``max(created_at, serial_wait_since)`` —— 与 service 900s 硬窗口
  的 ``_hard_baseline_epoch`` 同一把尺子（回炉/回收/重派会刷新 serial_wait_since）；
* ``claimed_at``        = 无专用列 → ``None``（当前 schema 无认领时刻，不伪造）；
* ``session_created_at`` = 该任务首条 ``task_messages.created_at``（会话建立的可观测近似）；
* ``task_started_at``   = ``agent_tasks.started_at``；历史行缺失且事件带 duration 时，用
  ``completed_at - duration`` 回推并置 ``estimated=True``；
* ``queue_wait_seconds`` = ``(task_started_at or completed_at) - queue_baseline_at``；
  仅未终态且未开始的任务回退 ``now``，终态缺完成时刻时派生值为 ``None``；
* ``exec_seconds``       = ``completed_at - task_started_at``。
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Optional

from src.kernel.task_states import TERMINAL_TASK_STATUSES

PHASE_WAITING_CLAIM = "waiting_claim"
PHASE_CLAIMED_NO_SESSION = "claimed_no_session"
PHASE_SERIAL_SESSION = "serial_session"
PHASE_RUNNING = "running"
PHASE_DONE = "done"

DEFAULT_WAIT_TIMEOUT_SECONDS = 900
DEFAULT_NO_SESSION_TIMEOUT_SECONDS = 600


def parse_epoch(value: Any) -> Optional[float]:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _iso(epoch: Optional[float]) -> str:
    if epoch is None:
        return ""
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _seconds(later: Optional[float], earlier: Optional[float]) -> Optional[int]:
    if later is None or earlier is None:
        return None
    return int(round(max(0.0, float(later) - float(earlier))))


def queue_baseline_epoch(created_at: Any, serial_wait_since: Any = "") -> Optional[float]:
    epochs = [e for e in (parse_epoch(created_at), parse_epoch(serial_wait_since)) if e is not None]
    return max(epochs) if epochs else None


def classify_waiting_phase(*, status: str, task_started_at: Any = "",
                           runtime_session_id: str = "", waited_seconds: Optional[int] = None,
                           wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
                           no_session_timeout_seconds: int = DEFAULT_NO_SESSION_TIMEOUT_SECONDS,
                           serialized: bool = False) -> tuple[str, bool]:
    st = (status or "").strip().lower()
    if (str(task_started_at or "")).strip():
        return (PHASE_DONE if st in TERMINAL_TASK_STATUSES else PHASE_RUNNING), False
    if st in TERMINAL_TASK_STATUSES:
        return PHASE_DONE, False
    if st == "dispatched" and not (runtime_session_id or "").strip():
        phase = PHASE_CLAIMED_NO_SESSION
        threshold = int(no_session_timeout_seconds)
    else:
        phase = PHASE_WAITING_CLAIM
        threshold = int(wait_timeout_seconds)
    if serialized:
        return PHASE_SERIAL_SESSION, False
    return phase, bool(waited_seconds is not None and waited_seconds >= threshold)


def build_timeline(*, created_at: Any = "", serial_wait_since: Any = "",
                   task_started_at: Any = "", completed_at: Any = "",
                   first_message_at: Any = "", event_started_at: Any = "",
                   event_completed_at: Any = "", duration: Any = None,
                   status: str = "", now: Optional[float] = None) -> dict:
    _now = time.time() if now is None else float(now)
    _terminal = (status or "").strip().lower() in TERMINAL_TASK_STATUSES
    estimated = False

    enqueued_epoch = parse_epoch(created_at)
    if enqueued_epoch is None:
        enqueued_epoch = parse_epoch(event_started_at)
        if enqueued_epoch is not None:
            estimated = True

    baseline_epoch = queue_baseline_epoch(created_at, serial_wait_since)
    _baseline_estimated = False
    if baseline_epoch is None:
        baseline_epoch = parse_epoch(event_started_at)
        if baseline_epoch is not None:
            _baseline_estimated = True
            estimated = True

    session_epoch = parse_epoch(first_message_at)
    completed_epoch = parse_epoch(completed_at) or parse_epoch(event_completed_at)

    started_epoch = parse_epoch(task_started_at)
    if started_epoch is None:
        # 历史回退：completed_at - duration（与 events.duration 同源）
        try:
            _dur = None if duration in (None, "") else float(duration)
        except Exception:
            _dur = None
        if completed_epoch is not None and _dur is not None and _dur >= 0:
            started_epoch = max(0.0, completed_epoch - _dur)
            estimated = True

    wait_end_epoch = started_epoch
    if wait_end_epoch is None:
        if completed_epoch is not None:
            wait_end_epoch = completed_epoch
        elif not _terminal:
            wait_end_epoch = _now

    queue_wait = _seconds(wait_end_epoch, baseline_epoch)
    exec_seconds = _seconds(completed_epoch, started_epoch)
    total_end_epoch = (completed_epoch if completed_epoch is not None
                       else (None if _terminal else _now))
    total_seconds = _seconds(total_end_epoch, enqueued_epoch)
    enqueued_to_session = _seconds(session_epoch, enqueued_epoch)

    return {
        "enqueued_at": _iso(enqueued_epoch),
        "queue_baseline_at": _iso(baseline_epoch),
        "claimed_at": None,
        "session_created_at": _iso(session_epoch),
        "task_started_at": _iso(started_epoch),
        "completed_at": _iso(completed_epoch),
        "queue_wait_seconds": queue_wait,
        "exec_seconds": exec_seconds,
        "total_seconds": total_seconds,
        "enqueued_to_session_seconds": enqueued_to_session,
        "estimated": estimated,
        "sources": {
            "enqueued_at": "agent_tasks.created_at" if parse_epoch(created_at) is not None
            else ("events.started_at" if enqueued_epoch is not None else "missing"),
            "queue_baseline_at": ("events.started_at" if _baseline_estimated
                                  else "max(created_at, serial_wait_since)")
            if baseline_epoch is not None else "missing",
            "claimed_at": "not_instrumented",
            "session_created_at": "task_messages.min(created_at)" if session_epoch is not None
            else "missing",
            "task_started_at": "agent_tasks.started_at" if parse_epoch(task_started_at) is not None
            else ("completed_at-duration" if started_epoch is not None else "missing"),
        },
    }