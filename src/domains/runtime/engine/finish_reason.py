"""运行时任务终态语义（Issue #4902）。

背景：历史实现把 ``exit_code=0`` / ``status=completed`` 当作任务成功的唯一判据，
超时截断、agent 静默挂起、写权限阻断仍可能以 ``completed`` 收口，事件没有
``finish_reason``/``terminal``/``stalled`` 三元语义，监控与 eval 只能轮询业务步骤。

本模块是终态语义的**单一来源**（写入侧 scheduler/cascade 与读取侧 pipeline/聚合共用）：

- ``finish_reason`` 取值：completed / timeout / stalled / blocked_permission /
  cancelled / failed（``failed`` 是普通非零退出/未分类失败的兜底值，其余五项
  为 Spec 明确要求的终态分类）；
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
    "stall",
    "agent 静默",
    "无进展",
    "假死",
    "heartbeat_lost",
    "heartbeat missing",
)

#: 「完成但执行流曾静默」——终态可以是 completed，但 stalled 标记仍须可见。
_STALL_FLAG_HINTS = _STALL_HINTS + (
    "self_reported_stream_lost",
    "stream_lost",
)


def _text_of(value) -> str:
    """把 errors/result/failure_info 等异形输入摊平成可检索文本。"""
    if value is None:
        return ""
    if isinstance(value, dict):
        return " ".join(_text_of(v) for v in value.values())
    if isinstance(value, (list, tuple, set)):
        return " ".join(_text_of(v) for v in value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        # errors 列历史写入是 JSON 字符串（list[dict]/list[str]/dict）。
        if text[:1] in "[{":
            try:
                return _text_of(json.loads(text))
            except (TypeError, ValueError):
                return text
        return text
    return str(value)


def _has_any(text: str, hints) -> bool:
    low = (text or "").lower()
    return any(h in low for h in hints)


def normalize_finish_reason(value) -> str:
    """归一外部传入的 finish_reason；未知值返回空串（交由推导兜底）。"""
    text = str(value or "").strip().lower()
    return text if text in FINISH_REASONS else ""


def is_terminal_status(status) -> bool:
    return str(status or "").strip().lower() in TERMINAL_STATUSES


def _normalize_status(status) -> str:
    st = str(status or "").strip().lower()
    return FINISH_COMPLETED if st == "success" else st


def derive_finish_reason(*, status="", exit_code=None, errors=None, result="",
                         failure_info=None, task_status="") -> str:
    """由任务/事件既有信号推导 finish_reason（纯函数）。

    优先级：显式 finish_reason > cancelled > 权限阻断 > 超时 > 无进展 > 完成/失败。
    权限阻断优先于超时/无进展，保证「写文件被拒后静默」最终归入
    ``blocked_permission`` 而不是被收口成 timeout/stalled。
    """
    info = failure_info if isinstance(failure_info, dict) else {}
    explicit = normalize_finish_reason(info.get("finish_reason"))
    if explicit:
        return explicit

    st = _normalize_status(status) or _normalize_status(task_status)
    text = " ".join(p for p in (_text_of(failure_info), _text_of(errors),
                                str(result or "")) if p)

    if st == FINISH_CANCELLED or info.get("phase") == "cancelled":
        return FINISH_CANCELLED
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
    if st == FINISH_COMPLETED:
        try:
            code = int(exit_code) if exit_code is not None else None
        except (TypeError, ValueError):
            code = None
        # completed 但非零退出 → 不是成功完成。
        if code is not None and code != 0:
            return FINISH_FAILED
        return FINISH_COMPLETED
    if st in ("failed", "timeout_failed"):
        return FINISH_FAILED
    return ""


def derive_stalled(*, finish_reason="", status="", errors=None, result="",
                   failure_info=None, stalled=None) -> bool:
    """是否落 stalled 标记（显式值优先，其次 finish_reason/信号文本）。"""
    if stalled is not None:
        return bool(stalled)
    if finish_reason == FINISH_STALLED:
        return True
    text = " ".join(p for p in (_text_of(failure_info), _text_of(errors),
                                str(result or "")) if p)
    if _has_any(text, _STALL_FLAG_HINTS):
        return True
    return False


def terminal_fields(*, status="", exit_code=None, errors=None, result="",
                    failure_info=None, task_status="", stalled=None) -> dict:
    """输出聚合视图/事件段统一使用的终态三元组。"""
    reason = derive_finish_reason(
        status=status, exit_code=exit_code, errors=errors, result=result,
        failure_info=failure_info, task_status=task_status)
    return {
        "finish_reason": reason,
        "terminal": is_terminal_status(status) or is_terminal_status(task_status),
        "stalled": derive_stalled(
            finish_reason=reason, status=status, errors=errors, result=result,
            failure_info=failure_info, stalled=stalled),
    }


def counts_as_success(*, status="", exit_code=None, errors=None, result="",
                      failure_info=None) -> bool:
    """任务是否计为「成功交付」（健康分/成功率口径）。

    成功 = finish_reason 为 completed 且退出码为 0/缺省；超时、无进展、权限阻断、
    cancelled、普通 failed 一律不计成功。
    """
    return derive_finish_reason(
        status=status, exit_code=exit_code, errors=errors, result=result,
        failure_info=failure_info) == FINISH_COMPLETED


def completion_mismatch(*, pipeline_status: str, review_status: str,
                        has_delivery=None, delivery_stage_present: bool = False,
                        suppressed: bool = False, stage_check: bool = True) -> dict:
    """判定「pipeline 已 completed 但交付未完成」的 mismatch 信号。

    - ``stage_not_advanced``：执行完成但需求仍停在途（非 pending_review/completed）；
    - ``no_delivery``：存在 coding/sre 交付段、执行完成且无 PR/分支证据。

    ``stage_not_advanced`` 受 ``stage_check`` 控制：正常推进窗口内（reconcile 尚未
    前移 stage）先由停滞宽限吸收，避免刚完成即误报；``no_delivery`` 是确定性证据，
    不受宽限影响。``suppressed=True``（已收口/已取消/等待用户）不报 mismatch。
    """
    out = {"mismatch": False, "mismatch_reasons": [], "stalled": False}
    if suppressed or str(pipeline_status or "").strip() != FINISH_COMPLETED:
        return out
    reasons: list[str] = []
    if stage_check and str(review_status or "").strip() not in ("pending_review", "completed"):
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
    "normalize_finish_reason",
    "is_terminal_status",
    "derive_finish_reason",
    "derive_stalled",
    "terminal_fields",
    "counts_as_success",
    "completion_mismatch",
]