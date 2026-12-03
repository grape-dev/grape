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

#: completed 也可落 stalled 的唯一显式线索（Spec 规则 7）。
_STREAM_LOST_HINTS = (
    "self_reported_stream_lost",
    "stream_lost",
)

#: 「完成但执行流曾静默」——终态可以是 completed，但 stalled 标记仍须可见。
_STALL_FLAG_HINTS = _STALL_HINTS + _STREAM_LOST_HINTS


def text_of(value) -> str:
    """把 errors/result/failure_info 等异形输入摊平成可检索文本。"""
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
        # errors 列历史写入是 JSON 字符串（list[dict]/list[str]/dict）。
        if text[:1] in "[{":
            try:
                return text_of(json.loads(text))
            except (TypeError, ValueError):
                return text
        return text
    return str(value)


_ASCII_HINT_RES: dict[str, re.Pattern] = {}


def _ascii_hint_re(hint: str) -> re.Pattern:
    """ASCII 提示词按词边界匹配；缓存避免每次推导重编译。"""
    pat = _ASCII_HINT_RES.get(hint)
    if pat is None:
        # 用「非字母数字」而非 \b 作边界：错误码形如 NO_PROGRESS_FAILED /
        # TIMEOUT_FAILED，下划线属于 \w 会让 \b 失配。
        pat = re.compile(r"(?<![a-z0-9])" + re.escape(hint) + r"(?![a-z0-9])")
        _ASCII_HINT_RES[hint] = pat
    return pat


def _has_any(text: str, hints) -> bool:
    """提示词匹配：ASCII 用词边界（避免 install 命中 stall），中文按子串。

    Issue #4902 复审：历史裸子串匹配会把 ``npm install`` / ``timeout config``
    这类正常文本误判为 stall/timeout，必须按词边界收敛。
    """
    low = (text or "").lower()
    for h in hints:
        if h.isascii():
            if _ascii_hint_re(h).search(low):
                return True
        elif h in low:
            return True
    return False


def _signal_text(failure_info=None, errors=None, result="") -> str:
    """把 failure_info/errors/result 摊平成可检索文本（推导与 stalled 共用）。"""
    return " ".join(p for p in (text_of(failure_info), text_of(errors),
                                str(result or "")) if p)


def _structured_signal_text(failure_info=None, errors=None) -> str:
    """只提取结构化归因字段（phase/error_code/reason），排除自由文本。

    completed 任务不得按结果/结论文本嗅探失败语义，但 ``failure_info.phase`` /
    ``error_code`` 这类确定性归因仍须采信（Spec 判定规则 3/4/5）。

    Issue #4902 复审：``errors`` 可能来自 DB 的 JSON 字符串（如
    ``'[{"error_code":"EROFS"}]'``）或纯字符串（``'[SELF_REPORTED_STREAM_LOST]...'``），
    不能只认 list[dict]；先按 :func:`text_of` 口径解析再提取结构化字段。
    """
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

    if st == FINISH_CANCELLED or info.get("phase") == "cancelled":
        return FINISH_CANCELLED
    # 已声明 completed 的任务不再嗅探 free-text result（正常结论里出现
    # timeout/stall/permission 字样，如 "npm install completed"，不得抹黑成功）；
    # 但结构化归因（failure_info.phase/error_code、errors 里的错误码）仍须采信，
    # 否则 "completed + phase=timeout/blocked_permission" 会被误判成功。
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
        # completed 但非零退出 → 不是成功完成。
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
    """是否落 stalled 标记（显式值优先，其次 finish_reason/信号文本）。

    Issue #4902 复审：completed 任务的结论文本不得参与 stalled 嗅探——
    「implemented no_progress detection」这类正常结论不是挂起信号；completed
    只保留 Spec 规则 7 的 ``SELF_REPORTED_STREAM_LOST`` 显式线索（errors/
    failure_info），与 ``derive_finish_reason`` 对 completed 的口径一致。
    """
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
    """输出聚合视图/事件段统一使用的终态三元组。

    Issue #4902 复审：非终态（queued/dispatched/running）不得按展示用
    summary/result 文本嗅探出 timeout/stalled；只有显式 ``failure_info.
    finish_reason`` 才允许给非终态事件定终态。正常任务在途时三元组为空。
    """
    info = failure_info if isinstance(failure_info, dict) else {}
    explicit = normalize_finish_reason(info.get("finish_reason"))
    # 显式 finish_reason 即已给出终态归因，terminal 必须同步为真，
    # 否则 running/failed 事件会出现 finish_reason=timeout 但 terminal=False 的矛盾。
    terminal = (is_terminal_status(status) or is_terminal_status(task_status)
                or bool(explicit))
    if not terminal:
        return {"finish_reason": "", "terminal": False, "stalled": False}
    reason = derive_finish_reason(
        status=status, exit_code=exit_code, errors=errors, result=result,
        failure_info=failure_info, task_status=task_status)
    # 已落库的 stalled 是写入侧（scheduler/service）的显式结论，读侧必须原样透出，
    # 否则 completed + SELF_REPORTED_STREAM_LOST 会在事件/段回读时丢失 stalled（规则 7）。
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
    """任务是否计为「成功交付」（健康分/成功率口径）。

    成功 = finish_reason 为 completed 且退出码为 0/缺省；超时、无进展、权限阻断、
    cancelled、普通 failed 一律不计成功。
    """
    return derive_finish_reason(
        status=status, exit_code=exit_code, errors=errors, result=result,
        failure_info=failure_info) == FINISH_COMPLETED


def completion_mismatch(*, pipeline_status: str, review_status: str,
                        has_delivery=None, delivery_stage_present: bool = False,
                        suppressed: bool = False, terminal: bool = False) -> dict:
    """判定「pipeline 已 completed 但交付未完成」的 mismatch 信号。

    - ``stage_not_advanced``：执行完成但需求仍停在途（非 pending_review/completed）；
    - ``no_delivery``：存在 coding/sre 交付段、执行完成且无 PR/分支证据。

    ``stage_not_advanced`` 不受停滞宽限抑制：completed 即暴露（Spec #4902）。
    ``suppressed=True``（人工闸门 pending_review / 已取消 / 等待用户等暂停态）
    不报 mismatch。
    Issue #5361：``terminal=True``（Issue 已 closed/cancelled）仅抑制
    ``stage_not_advanced``（需求已收口，不该再判「阶段未推进」），``no_delivery``
    等真实交付诊断仍保留；``stage_not_advanced`` 只作诊断项，不复用 stalled。
    """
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
