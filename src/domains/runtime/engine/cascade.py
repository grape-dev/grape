from __future__ import annotations

import os
import random
from typing import Any, Dict, Optional, Tuple

TRIGGER_UPDATE_TASK_STATUS = "update_task_status"
TRIGGER_SWEEPER = "sweeper"
TRIGGER_CONVERGE_EVENT = "converge_event"
CASCADE_TRIGGERS = (TRIGGER_UPDATE_TASK_STATUS, TRIGGER_SWEEPER, TRIGGER_CONVERGE_EVENT)

# ===== 补偿结论来源（cascade_reason）=====
REASON_SYNTHESIZED = "report_missing_synthesized"
REASON_BACKFILLED = "report_missing_backfilled"
CASCADE_REASONS = (REASON_SYNTHESIZED, REASON_BACKFILLED)

CASCADE_NOTICE = "系统补偿，原始回报丢失"

# ===== 同事务收敛失败归因（Issue #5166）=====
#: 任务终态写与事件终态写同事务收敛，退避重试用尽后写入的 failure_phase。
#: 它标记「任务已终态、事件终态写始终未成功」，供 sweeper 精确归因而非笼统
#: 记成「原始回报丢失」。
FAILURE_PHASE_CASCADE_CONVERGE = "cascade_converge"

#: 同事务收敛失败归因的错误码（落 events.failure_info.error_code）。
ERROR_CODE_CASCADE_CONVERGE = "CASCADE_CONVERGE_FAILED"

#: 单次终态回报内部的短退避重试次数与基值（秒）；可用同名环境变量覆盖。
#: Issue #5166 数值五源④ measured 定案（MR !3108 架构复审 F2/B2）：sqlite 同相位
#: 锁风暴实测（8/16/32 线程）当前 3 次残余失败率 10%~54%，改 5 次后 32 线程（8×
#: 副本上界）同相位 0 残余失败；最坏总退避 ≈1.55s 仍远小于终态回报时限。
#: （evidence-v2/cascade_retry_measurement.md）
CASCADE_ATOMIC_RETRY_ATTEMPTS = 5
CASCADE_ATOMIC_RETRY_BASE_SECONDS = 0.05
#: 退避上限/抖动：实测将 jitter 提至 ±0.5、max 提至 1.0 才能在同相位风暴下解耦
#: 重试相位（0.25 抖动下 ±12ms 不足以错开），同上 evidence 文件。
CASCADE_ATOMIC_RETRY_MAX_SECONDS = 1.0
#: 退避抖动比例（±）：副本同相位遇到锁风暴时避免同一时刻齐步重试再次撞锁。
CASCADE_ATOMIC_RETRY_JITTER_RATIO = 0.5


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

_EVENT_TERMINAL_STATUSES = ("completed", "failed", "cancelled")

#: 任务终态 → (事件终态, exit_code 兜底)。
#: `timeout_failed` 不是 events.status 的枚举值（新增枚举会波及状态机/去重/展示），
#: 故映射为 failed + -1：既不把超时失败记成完成，也不扩散状态机改动。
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
        # Issue #4902 复审（规则 6/1）：completed 也必须保留原始 exit_code——
        # 信号终止但有产出的任务以 completed + 负 exit_code 写入，恒归零会把
        # 「completed 但未成功」抹成 completed/0，事件级与 task 级口径分裂。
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


#: 终态语义说明（保留 #587 时代各变体携带的信息，不再用「任务已完成：级联收敛」这类措辞）
_STATUS_NOTES = {
    "cancelled": "任务已取消，cancel 不作为业务通过，保留事件独立终态",
    "failed": "任务失败，未收到详写终态回报",
    "timeout_failed": "任务超时失败（worker 未在阈值内自报），不得记为成功",
}


def build_cascade_result(*, task_status: str, prev_event_status: str,
                         triggered_by: str) -> str:
    _st = (task_status or "").strip()
    _text = (f"{CASCADE_NOTICE}｜补偿路径={triggered_by or 'unknown'}"
             f"｜原始任务终态={_st or 'unknown'}"
             f"｜最后已知事件状态={prev_event_status or 'unknown'}")
    _note = _STATUS_NOTES.get(_st)
    if _note:
        _text += f"｜说明={_note}"
    return _text


def is_cascade_result_text(text: str) -> bool:
    _t = (text or "").strip()
    if not _t:
        return False
    if _t.startswith(CASCADE_NOTICE):
        return True
    # 历史固定文案：「任务已完成：级联收敛（回报丢失补偿）」/「级联收敛：任务{status}」/
    # 「任务已取消：级联收敛（…）」——#1938 前只有这几类以「级联收敛」自述的补写措辞。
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