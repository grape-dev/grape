from __future__ import annotations

import os
from datetime import datetime, timezone

from src.kernel.config import log
from src.domains.runtime.agents.termination_attribution import (
    RECOVERABLE_SOURCES,
    attribution_entry,
    build_server_fallback_attribution,
    extract_attribution,
    has_structured_block_reason,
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
    except Exception as exc:
        log.debug(f"termination_redispatch: notify failed {task_id}: {exc}")
    return _verdict_entry(action=ACTION_REQUEUED, source=source,
                          attempt=fresh_attempt, source_event_seq=source_event_seq,
                          reason="recoverable termination", recoverable=True)


def handle_task_failure(task_id: str, task: "dict | None", *, exit_code,
                        task_errors=None, result_text=None) -> "dict | None":
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        return None
    if code == 143:
        code = -15
    if code >= 0:
        return None
    task = task or {}
    _blocked = has_structured_block_reason(task_errors)
    attribution = extract_attribution(task_errors)
    if code == -1 and not attribution:
        return None
    if attribution and _blocked:
        _src = str(attribution.get("termination_source") or "")
        if _src in RECOVERABLE_SOURCES or _src == "startup_kill":
            attribution = {**attribution, "termination_source": "unknown",
                           "recoverable": False}
    fallback = False
    if not attribution:
        had_output = bool(
            str(task.get("result_text") or "").strip()
            or str(result_text or "").strip())
        attribution = build_server_fallback_attribution(
            code, started_at=task.get("started_at"),
            had_output=had_output, has_structured_reason=_blocked)
        if not attribution:
            return None
        fallback = True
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
    if status == "queued":
        entry = _verdict_entry(action=ACTION_ALREADY, source=source, attempt=attempt,
                               source_event_seq=source_event_seq,
                               reason="task already queued", recoverable=recoverable)
        return {"action": ACTION_ALREADY, "reason": "task already queued",
                "entry": entry, "attribution": attribution, "fallback": fallback}
    if not recoverable:
        entry = _verdict_entry(action=ACTION_NOT_RECOVERABLE, source=source,
                               attempt=attempt, source_event_seq=source_event_seq,
                               reason=f"non_recoverable:{source}")
        return {"action": ACTION_NOT_RECOVERABLE, "reason": f"non_recoverable:{source}",
                "entry": entry, "attribution": attribution, "fallback": fallback}
    if attempts >= retry_limit():
        entry = _verdict_entry(action=ACTION_EXHAUSTED, source=source, attempt=attempt,
                               source_event_seq=source_event_seq,
                               reason=f"attempt_limit_reached:{attempts}",
                               recoverable=True)
        log.info(f"termination_redispatch: task {task_id} retry exhausted "
                 f"(attempts={attempts}, source={source})")
        return {"action": ACTION_EXHAUSTED, "reason": f"attempt_limit_reached:{attempts}",
                "entry": entry, "attribution": attribution, "fallback": fallback}
    entry = _requeue(task_id, source=source, attribution=attribution)
    if entry is None:
        return None
    action = entry["action"]
    return {"action": action, "reason": entry.get("reason", ""), "entry": entry,
            "attribution": attribution, "fallback": fallback}