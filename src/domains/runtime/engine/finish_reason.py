"""运行时任务终态语义（Issue #4902）。

背景：历史实现把 ``exit_code=0`` / ``status=completed`` 当作任务成功的唯一判据，
超时截断、agent 静默挂起、写权限阻断仍可能以 ``completed`` 收口，事件没有
``finish_reason``/``terminal``/``stalled`` 三元语义，监控与 eval 只能轮询业务步骤。

本模块是终态语义的**单一来源**（写入侧 scheduler/cascade 与读取侧 pipeline/聚合共用）：

- ``finish_reason`` 取值：completed / timeout / stalled / blocked_permission /
  cancelled / failed / provider_empty_response（``failed`` 是普通非零退出/未分类
  失败的兜底值，``provider_empty_response`` 是可重试的 provider 空内容终态，
  其余为 Spec 明确要求的终态分类）；取值表与可重试判据见
  :mod:`src.domains.runtime.engine.finish_reason_terms`；
- ``terminal``：是否已终态（completed/failed/cancelled/timeout_failed/success）；
- ``stalled``：是否为「无进展/静默挂起」或「completed 但未交付」的可见标记。

设计原则：
1. 判定为纯函数，输入来自库里已有信号（任务状态 / exit_code / errors /
   result / failure_info），**不新增数据库列**，存量任务按读取时兼容推导；
2. ``exit_code=0`` 只有在 ``finish_reason=completed`` 时才计成功——completed 但
   非零退出、超时、权限阻断、无进展一律不计为成功。
"""
from __future__ import annotations

import json
import re

from src.domains.runtime.engine.finish_reason_terms import (
    FINISH_BLOCKED_PERMISSION,
    FINISH_CANCELLED,
    FINISH_COMPLETED,
    FINISH_COMPLETED_WITH_ERRORS,
    FINISH_FAILED,
    FINISH_PROVIDER_EMPTY_RESPONSE,
    FINISH_REASONS,
    FINISH_STALLED,
    FINISH_TIMEOUT,
    RETRIABLE_FINISH_REASONS,
    is_retriable_finish_reason,
)
from src.domains.runtime.engine.provider_check import classify_provider_response
from src.domains.runtime.engine.result_validity import (
    has_completion_write_error_signal,
    error_entries as _error_entries,
)

TERMINAL_STATUSES = ("completed", "success", "failed", "cancelled", "timeout_failed")

# Issue #6692 R1: advisory error codes that record non-fatal side-effects
# (env injection failure, model-config alert). These must not influence
# finish_reason derivation — a completed task with an advisory error
# entry stays completed, not blocked_permission/timeout.
_ADVISORY_ERROR_CODES = frozenset({
    "LINKED_WORKTREES_INJECT_FAILED",
    "MODEL_CONFIG_ALERT",
})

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


def _filter_advisory_errors(errors):
    """Remove entries whose ``error_code`` is advisory before text extraction.

    Mirrors the filtering in ``_structured_signal_text`` so that the free-text
    path (``_signal_text``) and ``derive_stalled`` apply the same advisory
    suppression as the structured/completed path (Issue #6692 / CS3-08).
    """
    if isinstance(errors, str):
        text = errors.strip()
        if text[:1] in "[{":
            try:
                return _filter_advisory_errors(json.loads(text))
            except (TypeError, ValueError):
                return errors
        return errors
    if isinstance(errors, dict):
        if errors.get("error_code") in _ADVISORY_ERROR_CODES:
            return ""
        return errors
    if isinstance(errors, (list, tuple, set)):
        return [_f for _f in (_filter_advisory_errors(e) for e in errors) if _f]
    return errors


def _signal_text(failure_info=None, errors=None, result="") -> str:
    return " ".join(p for p in (text_of(failure_info),
                                text_of(_filter_advisory_errors(errors)),
                                str(result or "")) if p)


def _structured_signal_text(failure_info=None, errors=None) -> str:
    parts = []
    info = failure_info if isinstance(failure_info, dict) else {}
    parts.extend(str(info.get(k) or "") for k in ("phase", "error_code", "reason"))
    for entry in _error_entries(errors):
        if isinstance(entry, dict):
            # Issue #6692 R1: advisory error codes (linked-worktrees env
            # inject failure, model-config alert) must not pollute the
            # finish_reason signal — a completed task with an advisory
            # error entry should not be reclassified as blocked_permission
            # or timeout because the advisory reason happens to contain
            # "Permission denied" or "timed out".
            if entry.get("error_code") in _ADVISORY_ERROR_CODES:
                continue
            parts.extend(str(entry.get(k) or "")
                         for k in ("phase", "error_code", "reason"))
        elif isinstance(entry, str) and entry.strip():
            parts.append(entry.strip())
    return " ".join(p for p in parts if p)


def _has_completion_write_error(result, errors=None, failure_info=None) -> bool:
    """收尾写操作失败是否已确认（结构化错误码优先，短错误文本兜底）。"""
    return has_completion_write_error_signal(
        result_text=result, errors=errors, failure_info=failure_info)


def _looks_empty_provider_response(*texts) -> bool:
    """结构化信号/自由文本是否指向可重试的 provider 空内容失败（Issue #6445）。

    ``classify_provider_response`` 给出分类码，``is_retriable_finish_reason``
    决定该码是否走重试通道；终态推导与恢复决策共用这一对判据。
    """
    return any(
        is_retriable_finish_reason(classify_provider_response(t).get("kind"))
        for t in texts if t)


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
        if is_retriable_finish_reason(info.get("error_kind")):
            return FINISH_PROVIDER_EMPTY_RESPONSE
        # completed 但非零退出 → 不是成功完成。
        if code is not None and code != 0:
            return FINISH_FAILED
        if _has_completion_write_error(result, errors, failure_info):
            return FINISH_COMPLETED_WITH_ERRORS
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
    # provider 空响应的自由文本兜底只认结构化归因与 errors（引擎一手错误证据）；
    # 任务自述 result 可能只是在讨论空响应，不参与判定（Issue #6445）。
    if is_retriable_finish_reason(info.get("error_kind")) or \
            _looks_empty_provider_response(
                _structured_signal_text(failure_info, errors)):
        return FINISH_PROVIDER_EMPTY_RESPONSE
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
            p for p in (text_of(failure_info),
                        text_of(_filter_advisory_errors(errors))) if p)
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
    "FINISH_COMPLETED_WITH_ERRORS",
    "FINISH_TIMEOUT",
    "FINISH_STALLED",
    "FINISH_BLOCKED_PERMISSION",
    "FINISH_CANCELLED",
    "FINISH_FAILED",
    "FINISH_PROVIDER_EMPTY_RESPONSE",
    "FINISH_REASONS",
    "RETRIABLE_FINISH_REASONS",
    "TERMINAL_STATUSES",
    "text_of",
    "normalize_finish_reason",
    "is_terminal_status",
    "is_retriable_finish_reason",
    "derive_finish_reason",
    "derive_stalled",
    "terminal_fields",
    "counts_as_success",
    "completion_mismatch",
]
