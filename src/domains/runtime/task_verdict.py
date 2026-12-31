from __future__ import annotations

import json

from src.kernel.pipeline_constants import (
    TASK_NEXT_STEP_ALLOWED_VALUES,
    TASK_VERDICT_BLOCKING_VALUES,
    TASK_VERDICT_VALUES,
)
from src.kernel.config import log
from src.kernel.opt_truncate import opt_truncate

DEFAULT_RESUME_ENTRY = "awaiting_input"
STATUS_LIKE_NEXT_STEP_PREFIXES = (
    "blocked", "block", "fail", "failure", "error", "pass", "passed",
    "success", "succeeded", "cancel", "canceled", "cancelled", "completed",
    "pending", "running",
)
_LEGACY_NEXT_STEP_ALIASES = {
    "a2a_issue": "a2a_coding",
}
_LEGACY_NEXT_STEP_PATTERNS = (
    ("review", "reply_comment"),
    ("审查", "reply_comment"),
    ("clarify", "a2a_need_clarify"),
    ("done", "done"),
    ("完成", "done"),
)


def normalize_next_step(value) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("a2a-"):
        return "a2a_" + text[4:]
    if text in _LEGACY_NEXT_STEP_ALIASES:
        return _LEGACY_NEXT_STEP_ALIASES[text]
    return text


def legacy_next_step_map(value) -> str | None:
    text = str(value or "").strip().lower()
    if not text or text in TASK_NEXT_STEP_ALLOWED_VALUES:
        return text or None
    for pattern, mapped in _LEGACY_NEXT_STEP_PATTERNS:
        if pattern in text:
            return mapped
    return None


def normalize_verdict(value) -> str:
    return str(value or "").strip().lower()


def allowed_next_step_values() -> list[str]:
    return list(TASK_NEXT_STEP_ALLOWED_VALUES)


def allowed_verdict_values() -> list[str]:
    return list(TASK_VERDICT_VALUES)


def next_step_is_valid(value) -> bool:
    return not value or value in TASK_NEXT_STEP_ALLOWED_VALUES


def next_step_is_status_like(value) -> bool:
    return normalize_next_step(value).startswith(STATUS_LIKE_NEXT_STEP_PREFIXES)


def verdict_is_valid(value) -> bool:
    return not value or value in TASK_VERDICT_VALUES


def blocking_verdict_of(data) -> dict | None:
    if not isinstance(data, dict):
        return None
    verdict = normalize_verdict(
        data.get("verdict") or data.get("qa_verdict") or data.get("result_verdict"))
    if verdict not in TASK_VERDICT_BLOCKING_VALUES:
        try:
            from src.kernel.runtime_obs_metrics import record_task_verdict
            record_task_verdict("", "not_blocked")
        except (ImportError, AttributeError, TypeError, ValueError) as _oe:
            log.debug(f"task verdict observability skipped: {_oe}")
        return None
    try:
        from src.kernel.runtime_obs_metrics import record_task_verdict
        record_task_verdict(verdict, "declared")
    except (ImportError, AttributeError, TypeError, ValueError) as _oe:
        log.debug(f"task verdict observability skipped: {_oe}")
    raw_reason = (
        data.get("blocked_reason")
        or data.get("conclusion")
        or data.get("issue_summary")
        or data.get("result_text")
        or ""
    )
    reason = opt_truncate(str(raw_reason or "").strip(), "GRAPE_TASK_VERDICT_REASON_MAX") or f"verdict={verdict}"
    resume_entry = (
        opt_truncate(str(data.get("resume_entry") or "").strip(), "GRAPE_TASK_VERDICT_RESUME_MAX") or DEFAULT_RESUME_ENTRY)
    return {
        "verdict": verdict,
        "blocked_reason": reason,
        "resume_entry": resume_entry,
    }


def structured_of_result_text(result_text) -> dict | None:
    text = str(result_text or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def blocked_question_text(info: dict) -> str:
    reason = str((info or {}).get("blocked_reason") or "").strip()
    verdict = str((info or {}).get("verdict") or "").strip()
    resume_entry = (
        str((info or {}).get("resume_entry") or "").strip() or DEFAULT_RESUME_ENTRY)
    return (f"任务阻塞（verdict={verdict or 'blocked'}）：{reason}\n"
            f"恢复入口：{resume_entry}")


def declare_issue_blocked(task: dict, info: dict) -> dict:
    info = info or {}
    repo_key = str((task or {}).get("repo_key") or "")
    issue_id = str((task or {}).get("issue_id") or "")
    if not repo_key or not issue_id:
        return {"declared": False, "reason": "missing_issue_context"}
    from src.kernel.issue_ident import native_issue_number
    num = native_issue_number(issue_id)
    if not num:
        return {"declared": False, "reason": "invalid_issue_ident"}
    current_stage = ""
    try:
        from src.domains.runtime.issue_query import get_issue_stage
        st = get_issue_stage(repo_key, issue_id) or {}
        current_stage = str(st.get("stage") or "")
    except (AttributeError, TypeError) as e:
        log.warning(f"task verdict: read issue stage failed {repo_key}/{issue_id}: {e}")
        current_stage = ""
    task_agent = str((task or {}).get("agent_type") or "").strip()
    if current_stage and task_agent and current_stage != task_agent:
        return {"declared": False, "reason": "stage_already_advanced",
                "stage": current_stage}
    questions = blocked_question_text(info)
    try:
        from src.domains.runtime.issues_center import declare_issue_awaiting_input
        res = declare_issue_awaiting_input(
            repo_key, int(num), questions=questions, notify=True) or {}
    except Exception as e:
        log.warning(f"task verdict: declare awaiting_input failed {repo_key}/#{num}: {e}")
        res = {"changed": False, "reason": "error"}
    if res.get("changed"):
        try:
            from src.domains.runtime.awaiting_input import record_declaration
            record_declaration(repo_key, int(num), questions)
        except Exception as e:
            log.warning(f"task verdict: record declaration failed {repo_key}/#{num}: {e}")
    return {
        "declared": bool(res.get("changed")),
        "reason": str(res.get("reason") or ""),
        "status": str(res.get("status") or ""),
        "blocked_reason": info.get("blocked_reason") or "",
        "resume_entry": info.get("resume_entry") or DEFAULT_RESUME_ENTRY,
    }


def blocking_error_entry(info: dict) -> dict:
    info = info or {}
    return {
        "error_code": "TASK_VERDICT_BLOCKED",
        "verdict": info.get("verdict") or "blocked",
        "blocked_reason": info.get("blocked_reason") or "",
        "resume_entry": info.get("resume_entry") or DEFAULT_RESUME_ENTRY,
        "message": info.get("blocked_reason") or "",
    }


def blocking_failure_info(info: dict) -> dict:
    info = info or {}
    reason = info.get("blocked_reason") or ""
    return {
        "error_type": "VerdictBlocked",
        "phase": "finish",
        "phase_label": "收尾",
        "error_code": "TASK_VERDICT_BLOCKED",
        "message": reason,
        "reason": reason,
        "verdict": info.get("verdict") or "blocked",
        "blocked_reason": reason,
        "resume_entry": info.get("resume_entry") or DEFAULT_RESUME_ENTRY,
        "retryable": False,
    }
