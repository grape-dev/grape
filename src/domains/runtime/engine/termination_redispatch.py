"""信号终止的可恢复判定与幂等重派（Issue #6696）。

收口链路（complete_task / fail_task / direct 收尾）在 ``exit_code < 0`` 时调用本模块。
判定输入是 executor 上报的 ``TERMINATION_ATTRIBUTION`` 帧；无该帧（旧 worker）时返回 None，
既有恢复链路行为完全不变。

重派走标准回队入口 ``service.requeue_task``（force 回队 + started_at 代次条件 +
``terminate_for_requeue_safe`` + ``RECENT_FORCE_REQUEUE`` 守卫），本模块只补充
``attempts+1``、清空上一轮执行结果与归因/判定条目，不另写回队 UPDATE。

去重靠任务行状态与重试上限，不引入独立幂等键：回队后任务为 ``queued`` 且
``attempts`` 已推进，迟到的重复上报命中「已回队」直接返回 ``already_requeued``；
``attempts`` 达上限（默认一次）后不再回队，返回 ``exhausted``。``requeue_task`` 的
``status IN ('dispatched','running')`` 条件保证竞争窗口内不会二次回队。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

from src.kernel.config import log
from src.domains.runtime.agents.termination_attribution import (
    RECOVERABLE_SOURCES,
    attribution_entry,
    extract_attribution,
)

REDISPATCH_CODE = "TERMINATION_REDISPATCH"

ACTION_REQUEUED = "requeued"
ACTION_ALREADY = "already_requeued"
ACTION_SKIPPED = "skipped"
ACTION_EXHAUSTED = "exhausted"
ACTION_NOT_RECOVERABLE = "not_recoverable"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def retry_limit() -> int:
    # QA B2（Issue #6583）：信号终止重派上限——当前为临时工作值，定案需实测收敛。
    # 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
    #   1. 取值来源：本批新增（Issue #6696 信号终止重派），非既有配置迁移
    #   2. 上游约束：无——本服务自管，不透传上游参数
    #   3. 影响面：silent_timeout_sigterm 后的最大重派次数
    #   4. 回退路径：env TERMINATION_REDISPATCH_LIMIT 可覆盖（下限 1）
    #   5. 定案证据：<undecided: 需要 silent_timeout_sigterm 重派后二次成功率实测来收敛上限
    #      （过高→无效重派放大负载，过低→瞬时恢复机会被浪费）>
    try:
        return max(1, int(os.environ.get("TERMINATION_REDISPATCH_LIMIT", "1")))
    except (TypeError, ValueError):
        return 1


def _verdict_entry(*, action: str, source: str, attempt: int,
                   source_event_seq=None, reason: str = "",
                   recoverable: bool = False, upgrade_window: bool = False) -> dict:
    return {
        "error_code": REDISPATCH_CODE,
        "action": action,
        "termination_source": str(source or "unknown"),
        "recoverable": bool(recoverable),
        "upgrade_window": bool(upgrade_window),
        "attempt": int(attempt),
        "source_event_seq": source_event_seq,
        "reason": str(reason or ""),
        "at": _now_iso(),
    }


def _requeue(task_id: str, *, source: str, attribution: "dict | None") -> "dict | None":
    """经标准回队入口重派一次；返回 verdict 或 None（不回队，退回既有恢复链）。"""
    from src.domains.runtime.engine.service import get_task, requeue_task

    row = get_task(task_id)
    if not row:
        log.warning(f"termination_redispatch: task {task_id} vanished")
        return None
    status = str(row.get("status") or "")
    if status == "queued":
        return _verdict_entry(action=ACTION_ALREADY, source=source,
                              attempt=int(row.get("attempts") or 0),
                              source_event_seq=row.get("event_seq"),
                              reason="task already queued", recoverable=True)
    if status not in ("running", "dispatched"):
        return None
    fresh_attempt = int(row.get("attempts") or 0) + 1
    source_event_seq = row.get("event_seq")
    started_at = row.get("started_at")
    errors_extra = []
    if attribution:
        entry = attribution_entry(attribution)
        if entry:
            errors_extra.append(entry)
    errors_extra.append(_verdict_entry(
        action=ACTION_REQUEUED, source=source, attempt=fresh_attempt,
        source_event_seq=source_event_seq,
        reason="recoverable termination", recoverable=True))
    ok = requeue_task(
        task_id, force=True, expect_started_at=started_at or None,
        bump_attempts=True, clear_execution=True, errors_extra=errors_extra,
        event_result=f"信号终止（{source}）可恢复，任务已自动重派一次")
    if not ok:
        return None
    log.info(f"termination_redispatch: task {task_id} requeued "
             f"(source={source}, attempt={fresh_attempt})")
    try:
        from src.domains.runtime.engine.service import report_messages
        report_messages(task_id, [{
            "type": "task:retry",
            "data": f"信号终止来源 {source} 可恢复，任务已自动重派（attempt={fresh_attempt}）",
        }])
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响已完成的回队
        log.debug(f"termination_redispatch: notify failed {task_id}: {exc}")
    return _verdict_entry(action=ACTION_REQUEUED, source=source,
                          attempt=fresh_attempt, source_event_seq=source_event_seq,
                          reason="recoverable termination", recoverable=True)


def handle_task_failure(task_id: str, task: "dict | None", *, exit_code,
                        task_errors=None) -> "dict | None":
    """判定并执行一次幂等重派；返回 ``{"action", "reason", "entry"}`` 或 None。

    None 表示无 attribution（旧 worker）、非信号终止，或回队未成功——调用方保持既有
    恢复链路。``already_requeued`` 表示任务此前已回队（当前为 ``queued``），调用方应跳过
    本轮终态写入。``exit_code`` 的符号由本函数判定（143 按其信号语义归一为 -15），
    调用方无需再前置判断。
    """
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        return None
    # 128+n 是 shell 把信号折成正向退出码的约定：143 = 128+SIGTERM。executor 按 -15
    # 构造归因，若此处仍按正向码提前返回，专链永远读不到该归因。
    if code == 143:
        code = -15
    if code >= 0:
        return None
    attribution = extract_attribution(task_errors)
    if not attribution:
        return None
    task = task or {}
    status = str(task.get("status") or "")
    if status and status not in ("running", "dispatched", "queued"):
        return None
    source = str(attribution.get("termination_source") or "unknown")
    recoverable = bool(attribution.get("recoverable"))
    if not recoverable:
        recoverable = source in RECOVERABLE_SOURCES
    attempts = int(task.get("attempts") or 0)
    attempt = attempts + 1
    source_event_seq = task.get("event_seq")
    # 已回队（queued）的迟到重复上报：不再重派，调用方跳过终态写入。
    if status == "queued":
        entry = _verdict_entry(action=ACTION_ALREADY, source=source, attempt=attempt,
                               source_event_seq=source_event_seq,
                               reason="task already queued", recoverable=recoverable)
        return {"action": ACTION_ALREADY, "reason": "task already queued", "entry": entry}
    ctx = attribution.get("worker_context") or {}
    if ctx.get("upgrade_window"):
        entry = _verdict_entry(action=ACTION_SKIPPED, source=source, attempt=attempt,
                               source_event_seq=source_event_seq,
                               reason="upgrade_window", recoverable=recoverable,
                               upgrade_window=True)
        log.info(f"termination_redispatch: task {task_id} skip redispatch "
                 f"(upgrade_window, source={source})")
        return {"action": ACTION_SKIPPED, "reason": "upgrade_window", "entry": entry}
    if not recoverable:
        entry = _verdict_entry(action=ACTION_NOT_RECOVERABLE, source=source,
                               attempt=attempt, source_event_seq=source_event_seq,
                               reason=f"non_recoverable:{source}")
        return {"action": ACTION_NOT_RECOVERABLE, "reason": f"non_recoverable:{source}",
                "entry": entry}
    if attempts >= retry_limit():
        entry = _verdict_entry(action=ACTION_EXHAUSTED, source=source, attempt=attempt,
                               source_event_seq=source_event_seq,
                               reason=f"attempt_limit_reached:{attempts}",
                               recoverable=True)
        log.info(f"termination_redispatch: task {task_id} retry exhausted "
                 f"(attempts={attempts}, source={source})")
        return {"action": ACTION_EXHAUSTED, "reason": f"attempt_limit_reached:{attempts}",
                "entry": entry}
    entry = _requeue(task_id, source=source, attribution=attribution)
    if entry is None:
        return None
    action = entry["action"]
    return {"action": action, "reason": entry.get("reason", ""), "entry": entry}