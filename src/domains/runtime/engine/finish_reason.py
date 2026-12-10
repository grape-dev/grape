from __future__ import annotations

import json
import re

FINISH_COMPLETED = "completed"
FINISH_TIMEOUT = "timeout"
FINISH_STALLED = "stalled"
FINISH_BLOCKED_PERMISSION = "blocked_permission"
FINISH_CANCELLED = "cancelled"
FINISH_FAILED = "failed"

#: Spec 要求的终态分类（``failed`` 为普通失败兜底值，不改变五项业务语义）。
FINISH_REASONS = (
    FINISH_COMPLETED,
    FINISH_TIMEOUT,
    FINISH_STALLED,
    FINISH_BLOCKED_PERMISSION,
    FINISH_CANCELLED,
    FINISH_FAILED,
)

TERMINAL_STATUSES = ("completed", "success", "failed", "cancelled", "timeout_failed")

_PERMISSION_HINTS = (
    "permission denied",
    "read-only file system",
    "readonly file system",
    "operation not permitted",
    "eacces",
    "erofs",
    "eperm",
    "blocked_permission",
    "write denied",
    "writes are blocked",
    "写入被拒",
    "写入拒绝",
    "无写权限",
    "只读文件系统",
    "权限阻断",
)

_TIMEOUT_HINTS = (
    "timeout",
    "timed out",
    "timeout_failed",
    "deadline exceeded",
    "returncode=124",
    "超时",
)

_STALL_HINTS = (
    "no_progress",
    "no-progress",
    "no progress",
    "no_activity",
    "repeated_step",
    "repeated step",
    "stalled",
    "agent 静默",
    "无进展",
    "假死",
    "heartbeat_lost",
    "heartbeat missing",
)

_STREAM_LOST_HINTS = (
    "self_reported_stream_lost",
    "stream_lost",
)

_STALL_FLAG_HINTS = _STALL_HINTS + _STREAM_LOST_HINTS


def text_of(value) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return " ".join(text_of(v) for v in value.values())
    if isinstance(value, (list, tuple, set)):
        return " ".join(text_of(v) for v in value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        if text[:1] in "[{":
            try:
                return text_of(json.loads(text))
            except (TypeError, ValueError):
                return text
        return text
    return str(value)


_ASCII_HINT_RES: dict[str, re.Pattern] = {}


def _ascii_hint_re(hint: str) -> re.Pattern:
    pat = _ASCII_HINT_RES.get(hint)
    if pat is None:
        pat = re.compile(r"(?<![a-z0-9])" + re.escape(hint) + r"(?![a-z0-9])")
        _ASCII_HINT_RES[hint] = pat
    return pat


def _has_any(text: str, hints) -> bool:
    low = (text or "").lower()
    for h in hints:
        if h.isascii():
            if _ascii_hint_re(h).search(low):
                return True
        elif h in low:
            return True
    return False


def _signal_text(failure_info=None, errors=None, result="") -> str:
    return " ".join(p for p in (text_of(failure_info), text_of(errors),
                                str(result or "")) if p)


def _structured_signal_text(failure_info=None, errors=None) -> str:
    parts = []
    info = failure_info if isinstance(failure_info, dict) else {}
    parts.extend(str(info.get(k) or "") for k in ("phase", "error_code", "reason"))
    entries = errors
    if isinstance(entries, str):
        text = entries.strip()
        if text[:1] in "[{":
            try:
                entries = json.loads(text)
            except (TypeError, ValueError):
                pass
    if isinstance(entries, dict):
        entries = [entries]
    elif not isinstance(entries, (list, tuple, set)):
        entries = [entries] if entries is not None else []
    for entry in entries:
        if isinstance(entry, dict):
            parts.extend(str(entry.get(k) or "")
                         for k in ("phase", "error_code", "reason"))
        elif isinstance(entry, str) and entry.strip():
            parts.append(entry.strip())
    return " ".join(p for p in parts if p)


def normalize_finish_reason(value) -> str:
    text = str(value or "").strip().lower()
    return text if text in FINISH_REASONS else ""


def is_terminal_status(status) -> bool:
    return str(status or "").strip().lower() in TERMINAL_STATUSES


def _normalize_status(status) -> str:
    st = str(status or "").strip().lower()
    return FINISH_COMPLETED if st == "success" else st


def derive_finish_reason(*, status="", exit_code=None, errors=None, result="",
                         failure_info=None, task_status="") -> str:
    info = failure_info if isinstance(failure_info, dict) else {}
    explicit = normalize_finish_reason(info.get("finish_reason"))
    if explicit:
        return explicit

    st = _normalize_status(status) or _normalize_status(task_status)

    if st == FINISH_CANCELLED or info.get("phase") == "cancelled":
        return FINISH_CANCELLED
    if st == FINISH_COMPLETED:
        try:
            code = int(exit_code) if exit_code is not None else None
        except (TypeError, ValueError):
            code = None
        structured = _structured_signal_text(failure_info, errors)
        if _has_any(structured, _PERMISSION_HINTS):
            return FINISH_BLOCKED_PERMISSION
        if info.get("phase") == "timeout" or _has_any(structured, _TIMEOUT_HINTS):
            return FINISH_TIMEOUT
        if info.get("phase") in ("stalled", "no_progress") or \
                _has_any(structured, _STALL_HINTS):
            return FINISH_STALLED
        if code is not None and code != 0:
            return FINISH_FAILED
        return FINISH_COMPLETED

    text = _signal_text(failure_info, errors, result)
    if _has_any(text, _PERMISSION_HINTS):
        return FINISH_BLOCKED_PERMISSION
    if st == "timeout_failed" or info.get("phase") == "timeout":
        return FINISH_TIMEOUT
    if _has_any(text, _TIMEOUT_HINTS):
        return FINISH_TIMEOUT
    if info.get("phase") in ("stalled", "no_progress"):
        return FINISH_STALLED
    if _has_any(text, _STALL_HINTS):
        return FINISH_STALLED
    if st in ("failed", "timeout_failed"):
        return FINISH_FAILED
    return ""


def derive_stalled(*, finish_reason="", errors=None, result="",
                   failure_info=None, stalled=None) -> bool:
    if stalled is not None:
        return bool(stalled)
    if finish_reason == FINISH_STALLED:
        return True
    if finish_reason == FINISH_COMPLETED:
        explicit_text = " ".join(
            p for p in (text_of(failure_info), text_of(errors)) if p)
        return _has_any(explicit_text, _STREAM_LOST_HINTS)
    text = _signal_text(failure_info, errors, result)
    if _has_any(text, _STALL_FLAG_HINTS):
        return True
    return False


def terminal_fields(*, status="", exit_code=None, errors=None, result="",
                    failure_info=None, task_status="", stalled=None) -> dict:
    info = failure_info if isinstance(failure_info, dict) else {}
    explicit = normalize_finish_reason(info.get("finish_reason"))
    terminal = (is_terminal_status(status) or is_terminal_status(task_status)
                or bool(explicit))
    if not terminal:
        return {"finish_reason": "", "terminal": False, "stalled": False}
    reason = derive_finish_reason(
        status=status, exit_code=exit_code, errors=errors, result=result,
        failure_info=failure_info, task_status=task_status)
    explicit_stalled = info["stalled"] if "stalled" in info else stalled
    return {
        "finish_reason": reason,
        "terminal": terminal,
        "stalled": derive_stalled(
            finish_reason=reason, errors=errors, result=result,
            failure_info=failure_info, stalled=explicit_stalled),
    }


def counts_as_success(*, status="", exit_code=None, errors=None, result="",
                      failure_info=None) -> bool:
    return derive_finish_reason(
        status=status, exit_code=exit_code, errors=errors, result=result,
        failure_info=failure_info) == FINISH_COMPLETED


def completion_mismatch(*, pipeline_status: str, review_status: str,
                        has_delivery=None, delivery_stage_present: bool = False,
                        suppressed: bool = False, terminal: bool = False) -> dict:
    out = {"mismatch": False, "mismatch_reasons": [], "stalled": False}
    if suppressed or str(pipeline_status or "").strip() != FINISH_COMPLETED:
        return out
    reasons: list[str] = []
    if (not terminal
            and str(review_status or "").strip() not in ("pending_review", "completed")):
        reasons.append("stage_not_advanced")
    if delivery_stage_present and has_delivery is False:
        reasons.append("no_delivery")
    if not reasons:
        return out
    out["mismatch"] = True
    out["mismatch_reasons"] = reasons
    out["stalled"] = True
    return out


__all__ = [
    "FINISH_COMPLETED",
    "FINISH_TIMEOUT",
    "FINISH_STALLED",
    "FINISH_BLOCKED_PERMISSION",
    "FINISH_CANCELLED",
    "FINISH_FAILED",
    "FINISH_REASONS",
    "TERMINAL_STATUSES",
    "text_of",
    "normalize_finish_reason",
    "is_terminal_status",
    "derive_finish_reason",
    "derive_stalled",
    "terminal_fields",
    "counts_as_success",
    "completion_mismatch",
]
