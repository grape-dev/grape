from __future__ import annotations

import json
import os
import random
import threading
from typing import Any, Dict, Optional, Tuple

TRIGGER_UPDATE_TASK_STATUS = "update_task_status"
TRIGGER_SWEEPER = "sweeper"
TRIGGER_CONVERGE_EVENT = "converge_event"
CASCADE_TRIGGERS = (TRIGGER_UPDATE_TASK_STATUS, TRIGGER_SWEEPER, TRIGGER_CONVERGE_EVENT)

REASON_SYNTHESIZED = "report_missing_synthesized"
REASON_BACKFILLED = "report_missing_backfilled"
CASCADE_REASONS = (REASON_SYNTHESIZED, REASON_BACKFILLED)

CASCADE_NOTICE = "系统补偿，原始回报丢失"

CASCADE_CAUSE_NOTICE = "系统补偿"

_CANCELLED = "cancelled"
_CANCELLED_ERROR_TYPE = "CancelledByUser"

MAX_ORIGINAL_ERROR_CHARS = 320

FAILURE_PHASE_CASCADE_CONVERGE = "cascade_converge"

ERROR_CODE_CASCADE_CONVERGE = "CASCADE_CONVERGE_FAILED"

UNCONVERGED_REASON_MARKER = "未收敛原因="

CASCADE_ATOMIC_RETRY_ATTEMPTS = 5
CASCADE_ATOMIC_RETRY_BASE_SECONDS = 0.05
CASCADE_ATOMIC_RETRY_MAX_SECONDS = 1.0
CASCADE_ATOMIC_RETRY_JITTER_RATIO = 0.5

LOCK_WAIT_ERROR_CODES = (1205, 1213)
CASCADE_LOCK_RETRY_SECONDS = 30.0
CASCADE_LOCK_RETRY_BASE_SECONDS = 0.5
CASCADE_LOCK_RETRY_MAX_SECONDS = 5.0
CASCADE_LOCK_RETRY_ATTEMPTS = 8


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def is_db_lock_error(exc) -> bool:
    if exc is None:
        return False
    try:
        _args = getattr(exc, "args", None) or ()
        if _args and isinstance(_args[0], int) and _args[0] in LOCK_WAIT_ERROR_CODES:
            return True
    except (TypeError, IndexError):
        pass
    _text = str(exc).lower()
    return ("lock wait timeout" in _text or "deadlock found" in _text
            or ("try restarting transaction" in _text and "lock" in _text))


def lock_retry_attempts() -> int:
    return _env_int("CASCADE_LOCK_RETRY_ATTEMPTS", CASCADE_LOCK_RETRY_ATTEMPTS)


def lock_retry_total_seconds() -> float:
    return max(0.0, _env_float("CASCADE_LOCK_RETRY_SECONDS", CASCADE_LOCK_RETRY_SECONDS))


def lock_retry_delay(attempt: int) -> float:
    try:
        _exp = min(20, max(0, int(attempt) - 1))
        _raw = _env_float("CASCADE_LOCK_RETRY_BASE_SECONDS",
                          CASCADE_LOCK_RETRY_BASE_SECONDS) * (2 ** _exp)
        return min(_env_float("CASCADE_LOCK_RETRY_MAX_SECONDS",
                              CASCADE_LOCK_RETRY_MAX_SECONDS), max(0.0, _raw))
    except (TypeError, ValueError, OverflowError):
        return CASCADE_LOCK_RETRY_MAX_SECONDS


def atomic_retry_attempts() -> int:
    try:
        return max(1, int(os.environ.get("CASCADE_ATOMIC_RETRY_ATTEMPTS",
                                         str(CASCADE_ATOMIC_RETRY_ATTEMPTS))))
    except (TypeError, ValueError):
        return CASCADE_ATOMIC_RETRY_ATTEMPTS


def atomic_retry_delay(attempt: int) -> float:
    try:
        _base = float(os.environ.get("CASCADE_ATOMIC_RETRY_BASE_SECONDS",
                                     str(CASCADE_ATOMIC_RETRY_BASE_SECONDS)))
    except (TypeError, ValueError):
        _base = CASCADE_ATOMIC_RETRY_BASE_SECONDS
    try:
        _ratio = float(os.environ.get("CASCADE_ATOMIC_RETRY_JITTER_RATIO",
                                      str(CASCADE_ATOMIC_RETRY_JITTER_RATIO)))
    except (TypeError, ValueError):
        _ratio = CASCADE_ATOMIC_RETRY_JITTER_RATIO
    try:
        _ratio = min(1.0, max(0.0, _ratio))
        _exp = min(20, max(0, int(attempt) - 1))
        _raw = _base * (2 ** _exp)
        if _ratio > 0:
            _raw *= random.uniform(1.0 - _ratio, 1.0 + _ratio)
        return min(CASCADE_ATOMIC_RETRY_MAX_SECONDS, max(0.0, _raw))
    except (TypeError, ValueError, OverflowError):
        return CASCADE_ATOMIC_RETRY_MAX_SECONDS

EVENT_TERMINAL_STATUSES = ("completed", "failed", "cancelled")

_TERMINAL_STATE_MAP = {
    "completed": ("completed", 0),
    "failed": ("failed", 1),
    "cancelled": ("cancelled", -1),
    "timeout_failed": ("failed", -1),
    "blocked": ("failed", -1),
}


def cascade_event_terminal_state(task_status: str, exit_code: Optional[int] = None) -> Tuple[str, int]:
    _st = (task_status or "").strip()
    _ev, _ec = _TERMINAL_STATE_MAP.get(_st, ("failed", -1))
    if _ev == "completed":
        try:
            _completed_exit = int(exit_code) if exit_code is not None else 0
        except (TypeError, ValueError):
            _completed_exit = 0
        return "completed", _completed_exit
    if _ev == "cancelled":
        return "cancelled", -1
    if exit_code is None or int(exit_code) == 0:
        return _ev, _ec
    return _ev, int(exit_code)


_STATUS_NOTES = {
    "cancelled": "任务已取消，cancel 不作为业务通过，保留事件独立终态",
    "failed": "任务失败，未收到详写终态回报",
    "timeout_failed": "任务超时失败（worker 未在阈值内自报），不得记为成功",
}


def _error_entries(errors: Any) -> list:
    if errors is None:
        return []
    data = errors
    if isinstance(errors, str):
        text = errors.strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except Exception:
            return [text]
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, (list, tuple)):
        return [str(data)]
    out: list = []
    for entry in data:
        if isinstance(entry, dict):
            text = (entry.get("message") or entry.get("error")
                    or entry.get("error_code") or entry.get("reason") or "")
        else:
            text = entry
        text = str(text or "").strip()
        if text:
            out.append(text)
    return out


def summarize_original_error(errors: Any) -> str:
    parts = _error_entries(errors)
    if not parts:
        return ""
    text = "；".join(dict.fromkeys(parts))
    if len(text) > MAX_ORIGINAL_ERROR_CHARS:
        text = text[:MAX_ORIGINAL_ERROR_CHARS - 1] + "…"
    return text


def build_cascade_result(*, task_status: str, prev_event_status: str,
                         triggered_by: str, original_error: str = "",
                         original_reason: str = "") -> str:
    _st = (task_status or "").strip()
    _err = (original_error or "").strip()
    _reason = (original_reason or "").strip()
    if not _reason and _st == _CANCELLED:
        _reason = _CANCELLED
    _head = CASCADE_CAUSE_NOTICE if (_err or _reason) else CASCADE_NOTICE
    _parts = [
        _head,
        f"补偿路径={triggered_by or 'unknown'}",
        f"原始任务终态={_st or 'unknown'}",
        f"最后已知事件状态={prev_event_status or 'unknown'}",
    ]
    if _err:
        _parts.append(f"原始错误={_err}")
    elif not (_reason or _st == _CANCELLED):
        _parts.append("原始错误=缺失")
    if _reason and _reason != _err:
        _parts.append(f"{UNCONVERGED_REASON_MARKER}{_reason}")
    _text = "｜".join(_parts)
    _note = _STATUS_NOTES.get(_st)
    if _note:
        _text += f"｜说明={_note}"
    return _text


def converge_terminal(*, task_status: str, prev_event_status: str,
                      triggered_by: str, real_result: str = "",
                      original_errors: Any = None,
                      original_reason: str = "") -> Dict[str, Any]:
    _event_status, _exit_code = cascade_event_terminal_state(task_status)
    _real = (real_result or "").strip()
    if _real and not is_cascade_result_text(_real):
        return {
            "event_status": _event_status,
            "exit_code": _exit_code,
            "cascade_reason": REASON_BACKFILLED,
            "result": _real,
            "structured_output": (_real if is_structured_agent_output(_real) else None),
        }
    return {
        "event_status": _event_status,
        "exit_code": _exit_code,
        "cascade_reason": REASON_SYNTHESIZED,
        "result": build_cascade_result(
            task_status=task_status, prev_event_status=prev_event_status,
            triggered_by=triggered_by,
            original_error=summarize_original_error(original_errors),
            original_reason=(original_reason or "").strip()),
        "structured_output": None,
    }


NO_PROGRESS_DIAGNOSIS_NOTICE = "NO_PROGRESS("


def is_cascade_result_text(text: str) -> bool:
    _t = (text or "").strip()
    if not _t:
        return False
    if _t.startswith(CASCADE_NOTICE) or _t.startswith(CASCADE_CAUSE_NOTICE):
        return True
    if _t.startswith(NO_PROGRESS_DIAGNOSIS_NOTICE):
        return True
    if _t.startswith("级联收敛：") or "级联收敛（" in _t:
        return True
    return False


def is_compensation_state(*, event_status: str = "", result_text: str = "",
                          cascade_reason: str = "") -> bool:
    if (event_status or "").strip() == "cancelled":
        return True
    if (cascade_reason or "").strip() == REASON_SYNTHESIZED:
        return True
    return is_cascade_result_text(result_text)


def is_lock_aborted_compensation(*, result_text: str = "",
                                 failure_info: Any = None) -> bool:
    _info = failure_info if isinstance(failure_info, dict) else {}
    if (_info.get("phase") == FAILURE_PHASE_CASCADE_CONVERGE
            or _info.get("error_code") == ERROR_CODE_CASCADE_CONVERGE):
        return True
    return (UNCONVERGED_REASON_MARKER + FAILURE_PHASE_CASCADE_CONVERGE) in (result_text or "")


def is_sourceless_compensation(*, result_text: str = "", cascade_reason: str = "",
                               failure_info: Any = None, task_status: str = "") -> bool:
    if (cascade_reason or "").strip() != REASON_SYNTHESIZED:
        return False
    if is_lock_aborted_compensation(result_text=result_text, failure_info=failure_info):
        return False
    if (task_status or "").strip() == _CANCELLED:
        return False
    _info = failure_info if isinstance(failure_info, dict) else {}
    if _info:
        if (_info.get("error_code") == ERROR_CODE_CASCADE_CONVERGE
                or _info.get("phase") == FAILURE_PHASE_CASCADE_CONVERGE):
            return False
        if (str(_info.get("phase") or "").strip() == _CANCELLED
                or str(_info.get("error_type") or "").strip() == _CANCELLED_ERROR_TYPE):
            return False
        if _info.get("original_report_missing") is True:
            return True
        if (_info.get("error_type") or _info.get("message")
                or _info.get("stack_summary")):
            return False
    _t = (result_text or "").strip()
    if "｜未收敛原因=cascade_converge" in _t:
        return False
    if "｜原始错误=" in _t and "｜原始错误=缺失" not in _t:
        return False
    return _t.startswith(CASCADE_NOTICE) or _t.startswith(CASCADE_CAUSE_NOTICE)


def is_structured_agent_output(text: str) -> bool:
    _t = (text or "").strip()
    if not _t or not _t.startswith("{"):
        return False
    try:
        import json as _json
        _d = _json.loads(_t)
    except Exception:
        return False
    return isinstance(_d, dict) and bool(_d.get("actions") or _d.get("conclusion"))


def display_meta(*, cascade_reason: str = "", report_missing: Any = 0,
                 triggered_by: str = "", task_status: str = "",
                 prev_event_status: str = "", result_text: str = "") -> Dict[str, Any]:
    _reason = (cascade_reason or "").strip()
    _legacy = False
    if not _reason:
        if is_cascade_result_text(result_text):
            _reason = REASON_SYNTHESIZED
            _legacy = True
        else:
            return {
                "system_cascade": False,
                "report_missing": False,
                "cascade_reason": "",
                "cascade_triggered_by": "",
                "cascade_task_status": "",
                "cascade_prev_event_status": "",
                "cascade_label": "",
                "result_kind": "agent",
                "is_agent_conclusion": True,
            }
    _backfilled = _reason == REASON_BACKFILLED
    if _backfilled:
        _label = f"{CASCADE_NOTICE}（已从任务记录回填真实结论）"
        _kind = "system_compensation_backfilled"
    else:
        _label = f"{CASCADE_NOTICE}（历史记录，无归因）" if _legacy else CASCADE_NOTICE
        _kind = "system_compensation_synthesized"
    return {
        "system_cascade": True,
        "report_missing": _truthy_int(report_missing) or _legacy,
        "cascade_reason": _reason,
        "cascade_triggered_by": (triggered_by or "").strip(),
        "cascade_task_status": (task_status or "").strip(),
        "cascade_prev_event_status": (prev_event_status or "").strip(),
        "cascade_label": _label,
        "result_kind": _kind,
        "is_agent_conclusion": _backfilled,
    }


def _truthy_int(value: Any) -> bool:
    try:
        return bool(int(value or 0))
    except (TypeError, ValueError):
        return False


def normalize_label(value: str, fallback: str = "unknown") -> str:
    _v = (value or "").strip()
    if not _v:
        return fallback
    return _v[:64]


CASCADE_FIELDS = ("cascade_reason", "report_missing", "triggered_by",
                  "cascade_task_status", "cascade_prev_event_status")


def fetch_display_meta(cursor, seqs, result_by_seq: Optional[Dict[Any, str]] = None) -> Dict[int, Dict[str, Any]]:
    _seqs = [int(s) for s in (seqs or []) if s]
    if not _seqs:
        return {}
    out: Dict[int, Dict[str, Any]] = {}
    try:
        _ph = ",".join("?" * len(_seqs))
        rows = cursor.execute(
            f"SELECT seq, {', '.join(CASCADE_FIELDS)} FROM events "
            f"WHERE seq IN ({_ph})", _seqs).fetchall()
        for _r in rows or []:
            _seq = int(_r[0])
            _res = (result_by_seq or {}).get(_seq, "")
            out[_seq] = display_meta(
                cascade_reason=_r[1] or "", report_missing=_r[2] or 0,
                triggered_by=_r[3] or "", task_status=_r[4] or "",
                prev_event_status=_r[5] or "", result_text=_res)
    except Exception:
        return {}
    return out


def record_compensation(*, agent_type: str, scene_id: str, triggered_by: str,
                        task_status: str) -> None:
    return None


_detailed_terminal_lock = threading.Lock()
_detailed_terminal_tasks: Dict[str, int] = {}


def detailed_terminal_begin(task_id: str) -> bool:
    """登记「该 task 的详写终态正在本进程提交中」。

    返回是否登记成功（空 task_id 恒 False，调用方据此跳过配对的 end）。
    """
    if not task_id:
        return False
    with _detailed_terminal_lock:
        _detailed_terminal_tasks[task_id] = _detailed_terminal_tasks.get(task_id, 0) + 1
    return True


def detailed_terminal_end(task_id: str) -> None:
    """撤销登记（与 begin 严格配对；嵌套时计数递减，减到 0 才清除）。"""
    if not task_id:
        return
    with _detailed_terminal_lock:
        _n = _detailed_terminal_tasks.get(task_id, 0) - 1
        if _n > 0:
            _detailed_terminal_tasks[task_id] = _n
        else:
            _detailed_terminal_tasks.pop(task_id, None)


def is_detailed_terminal_in_progress(task_id: str) -> bool:
    """该 task 的详写终态是否正在本进程提交中（无标记/空 task_id 恒 False）。"""
    if not task_id:
        return False
    with _detailed_terminal_lock:
        return _detailed_terminal_tasks.get(task_id, 0) > 0