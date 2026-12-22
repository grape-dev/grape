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

# ===== 补偿结论来源（cascade_reason）=====
REASON_SYNTHESIZED = "report_missing_synthesized"
REASON_BACKFILLED = "report_missing_backfilled"
CASCADE_REASONS = (REASON_SYNTHESIZED, REASON_BACKFILLED)

CASCADE_NOTICE = "系统补偿，原始回报丢失"

#: 有原始错误可透传时的补偿前缀。此时不再冠以「原始回报丢失」——
#: 原始证据在 agent_tasks 里，把它据实写进 result 才能让失败计数与排障看到根因。
CASCADE_CAUSE_NOTICE = "系统补偿"

#: 补偿 result 里原始错误的可读长度上限。result 是事件列表/详情的摘要位，
#: 堆栈正文留在 failure_info.stack_summary，这里只保留足以定位根因的首段。
MAX_ORIGINAL_ERROR_CHARS = 320

# ===== 同事务收敛失败归因（Issue #5166）=====
#: 任务终态写与事件终态写同事务收敛，退避重试用尽后写入的 failure_phase。
#: 它标记「任务已终态、事件终态写始终未成功」，供 sweeper 精确归因而非笼统
#: 记成「原始回报丢失」。
FAILURE_PHASE_CASCADE_CONVERGE = "cascade_converge"

#: 同事务收敛失败归因的错误码（落 events.failure_info.error_code）。
ERROR_CODE_CASCADE_CONVERGE = "CASCADE_CONVERGE_FAILED"

#: 补偿 result 里「未收敛原因」的字段前缀（Issue #6869：显式未收敛归因的自证标记，
#: 发布校验据此把锁类打断与真·无源分桶）。
UNCONVERGED_REASON_MARKER = "未收敛原因="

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

# ===== 行锁类错误（1205/1213）的独立退避预算（Issue #6869）=====
#: 可重试的锁类错误码：1205 行锁等待超时、1213 死锁回滚。
LOCK_WAIT_ERROR_CODES = (1205, 1213)
#: 锁类重试的总墙钟预算、单次退避基值与上限、尝试次数上限。
#: 计次重试的最坏总退避 ≈1.55s，而生产行锁等待以数十秒计——按次重试会在锁释放
#: 前就耗尽，任务终态与事件终态因此分裂。预算只决定「还值不值得再试一次」，退避
#: 仍发生在调用方的 db_lock/event_lock 之外，不增加任何一次持锁时长。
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
    """是否为行锁类可重试错误（1205 行锁等待超时 / 1213 死锁）。

    只按驱动错误码与给出的文案判定，不做「任何 DB 报错都重试」——恒定失败
    （缺列、错配）必须在计次内耗尽，否则退避预算会把它们拖成每轮重试。
    """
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
    """锁类第 ``attempt`` 次重试前的退避秒数（指数增长，封顶 ``CASCADE_LOCK_RETRY_MAX_SECONDS``）。"""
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

#: events 终态枚举（Issue #6669 发布校验按此扫描全部终态，不只 failed）。
EVENT_TERMINAL_STATUSES = ("completed", "failed", "cancelled")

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


def _error_entries(errors: Any) -> list:
    """把 agent_tasks.errors 的多种形态归一为可读文本列表。

    errors 可能是 JSON 列表 / 单个对象 / 纯文本（旧 worker），也可能是嵌套的结构化
    条目（error_type/message/traceback）。补偿文案只取 message/error/error_code/reason
    这类一行可读字段，堆栈与结构化字段仍由 failure_info 承载。
    """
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
    """原始错误的单行摘要（无证据返回空串）。"""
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
    """合成补偿文案：始终保留任务终态/最后已知事件，有原始证据时同时透传。

    原始错误与原始任务终态是判断「真正的失败原因」的两个必需事实；只有两者都缺失
    才使用 ``CASCADE_NOTICE``（原始回报丢失）语义，使命中该文案的计数只统计真正
    无源的补偿。
    """
    _st = (task_status or "").strip()
    _err = (original_error or "").strip()
    _reason = (original_reason or "").strip()
    _head = CASCADE_CAUSE_NOTICE if (_err or _reason) else CASCADE_NOTICE
    _parts = [
        _head,
        f"补偿路径={triggered_by or 'unknown'}",
        f"原始任务终态={_st or 'unknown'}",
        f"最后已知事件状态={prev_event_status or 'unknown'}",
    ]
    if _err:
        _parts.append(f"原始错误={_err}")
    elif not _reason:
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
    """成功/失败/超时/取消四类终态的统一收敛结论。

    所有终态路径都经同一入口决定「事件终态 + 归因 + result」：
    - 有真实结论 → 回填真实结论（``report_missing_backfilled``），不让补偿文案覆盖；
    - 无真实结论 → 合成补偿文案，并优先透传 agent_tasks.errors 里的原始错误。
    """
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
    # Issue #6614 复审（R1）：无进展收口的 result_text 是 sweeper 的**诊断**
    # （`NO_PROGRESS(reason): stall_kind=...`），不是 Agent 结论。它必须与
    # 「级联合成结论」同等对待——否则 converge_terminal 会把诊断当「真实结论已回填」，
    # 既污染事件 result，又让补偿归因失效（#1938：补偿不得伪装成 Agent 结论）。
    if _t.startswith(NO_PROGRESS_DIAGNOSIS_NOTICE):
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


def is_lock_aborted_compensation(*, result_text: str = "",
                                 failure_info: Any = None) -> bool:
    """是否为「任务已终态、事件终态写被行锁打断」的补偿（Issue #6869）。

    这类补偿有明确归因（``phase=cascade_converge`` / ``error_code=CASCADE_CONVERGE_FAILED``
    / result 的 ``未收敛原因=cascade_converge``），与「真·无源回报」和「构建未部署」
    是三种不同原因；发布校验必须分开计，不能合成一句「fix not deployed」。
    """
    _info = failure_info if isinstance(failure_info, dict) else {}
    if (_info.get("phase") == FAILURE_PHASE_CASCADE_CONVERGE
            or _info.get("error_code") == ERROR_CODE_CASCADE_CONVERGE):
        return True
    return (UNCONVERGED_REASON_MARKER + FAILURE_PHASE_CASCADE_CONVERGE) in (result_text or "")


def is_sourceless_compensation(*, result_text: str = "", cascade_reason: str = "",
                               failure_info: Any = None) -> bool:
    """是否为「无原始错误」的补偿终态（发布校验判据）。

    只有合成补偿且原始证据缺失才算命中：已回填真实结论、已带显式未收敛归因
    （锁类打断，见 :func:`is_lock_aborted_compensation`）、或 failure_info 带
    ``original_report_missing=False`` 且含原始错误，都不属于修复未生效。

    事件已带 ``cascade_converge`` 归因（终态写被行锁打断、任务终态已提交）时，
    原始回报并未丢失，只是收敛未完成；它不能与「真·无源回报」同桶，否则锁等待
    复发会被持续误报成「修复未部署」。
    """
    if (cascade_reason or "").strip() != REASON_SYNTHESIZED:
        return False
    if is_lock_aborted_compensation(result_text=result_text, failure_info=failure_info):
        return False
    _info = failure_info if isinstance(failure_info, dict) else {}
    if _info:
        if (_info.get("error_code") == ERROR_CODE_CASCADE_CONVERGE
                or _info.get("phase") == FAILURE_PHASE_CASCADE_CONVERGE):
            return False
        if _info.get("original_report_missing") is True:
            return True
        if (_info.get("error_type") or _info.get("message")
                or _info.get("stack_summary")):
            return False
    _t = (result_text or "").strip()
    # Only cascade_converge gets the text-based exemption: its original report
    # wasn't lost, just convergence incomplete.  stalled / no_progress_hang
    # carry a real reason and must fall through to the original-error / notice
    # checks below, not be blanket-exempted (Issue CS3-08).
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


# ===== Issue #4522：详写终态提交中标记 =====
# 完成路径必须事件终态先行：update_event_complete 携带真实 agent_logs/结构化产出
# 落终态后，update_task_status 事务内的级联收敛才会把已终态事件当 no-op。若任务
# 终态先落，级联会把仍活跃的事件提前收敛成「回报丢失补偿」（report_missing=1），
# 随后详写被「已终态 → skip overwrite」挡掉，真实 payload 整体丢弃。
# 标记让级联在详写提交期间让位：详写立即落事件终态，真实丢报路径
# （sweeper/timeout/converge）无标记、不受影响。
# 标记是进程级状态——级联与详写同进程才有意义（本机 direct 执行即如此）。
_detailed_terminal_lock = threading.Lock()
#: task_id -> 登记计数（嵌套登记时减到 0 才清除）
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