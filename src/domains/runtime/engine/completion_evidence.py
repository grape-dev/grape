"""完成证据判定（Issue #6720）。

把「完成证据」做成与进程退出码平权的结构化判定，executor 产出侧、
direct 收尾与 service 收口共用这一单一判定器。

判定只读结构化字段：``structured_output.next_step`` 是否指向下一棒、
结构化交付结论（``actions`` 且 ``conclusion`` 同时存在）、
``handoff_guard.check_task_handoff`` 是否 ``status=ok``、以及 ``error_frames`` 里
是否有引擎一手错误帧。三态：

- ``complete``：命中任一完成证据且无一手错误帧；
- ``pending_verify``：无一手错误帧、存在自述文本但拿不到完成证据；
- ``none``：有一手错误帧，或无任何自述，维持失败。

``pending_verify`` 以 ``completed`` 终态加 ``awaiting_verify`` 标记落地，status 沿用
completed（设计决策「failure_info 标记 + status 沿用」），不是独立待核队列，不阻断下游。
review-pass 由 QA 的 ``next_step`` 推进 / ``handoff`` 落地承载，不单独作为输入。

判定用于正向非零退出（``exit_code > 0``）；负数退出是信号终止，终态归
``termination_redispatch`` 专链按归因判定，不进入本判定。

一手错误帧与合成诊断在产出侧就以 ``synthetic`` 标记分开，本模块不做文案匹配。
"""
from __future__ import annotations

from src.domains.runtime.handoff_guard import STATUS_OK
from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES

COMPLETE = "complete"
PENDING_VERIFY = "pending_verify"
NONE = "none"

EXIT_CODE_IGNORED_MARK = "exit_code_ignored_with_completion_evidence"
AWAITING_VERIFY_MARK = "awaiting_verify"

_COMPLETE_NEXT_STEPS = frozenset({"done", "complete", "completed", "finish", "finished"})
_TERMINATION_ONLY_CODES = frozenset({"TERMINATION_REDISPATCH", "TERMINATION_ATTRIBUTION"})


def _frame_text(entry) -> str:
    if isinstance(entry, dict):
        return str(entry.get("message") or entry.get("error")
                   or entry.get("detail") or "").strip()
    return str(entry or "").strip()


def _is_first_hand_error_frame(entry) -> bool:
    """引擎一手错误帧判定。

    ``error_frames`` 由引擎输出解析直接产出；本仓合成的诊断/收尾条目以
    ``synthetic=True`` 结构化标记。终止重派归因是动作而非错误。
    """
    if isinstance(entry, dict):
        if entry.get("synthetic"):
            return False
        if entry.get("error_code") in _TERMINATION_ONLY_CODES:
            return False
        return any(str(entry.get(k) or "").strip()
                   for k in ("error_code", "raw_type", "message", "code", "error_kind"))
    return bool(_frame_text(entry))


def has_real_error_frame(error_frames=None) -> bool:
    return any(_is_first_hand_error_frame(e) for e in (error_frames or []))


def has_structured_delivery(structured_output) -> bool:
    """结构化交付结论：``actions`` 与 ``conclusion`` 同时存在。

    service 收口的结构化交付复活（``_revive_to_success``）与完成证据判定共用本
    判据，避免两处各自判 ``actions∧conclusion``。
    """
    if not isinstance(structured_output, dict):
        return False
    return bool(structured_output.get("actions")
                and structured_output.get("conclusion"))


def next_step_advanced(structured_output, agent_type: str = "") -> bool:
    """``next_step`` 是否指向下一棒，而非自指、空值或未知指令。

    只认三种推进信号：收尾完成词、``a2a`` 交办出口（目标不是当前角色）、
    已知 Agent 角色（不是当前角色）。``retry``/``continue``/``pending`` 等
    自由指令不构成完成证据。
    """
    if not isinstance(structured_output, dict):
        return False
    nxt = str(structured_output.get("next_step") or "").strip().lower()
    if not nxt:
        return False
    if nxt in _COMPLETE_NEXT_STEPS:
        return True
    current = str(agent_type or "").strip().lower()
    if nxt.startswith("a2a"):
        target = nxt[3:].lstrip("_:- ")
        return not target or target != current
    if nxt in KNOWN_AGENT_ROLES:
        return nxt != current
    return False


def evaluate_completion_evidence(*, structured_output=None, result_text: str = "",
                                 error_frames=None, handoff_status: str = "",
                                 agent_type: str = "") -> dict:
    """返回 ``{"state", "evidence", "mark"}``。

    证据优先级：一手错误帧 → ``none``（真失败）；结构化交付结论 /
    ``next_step`` 推进 / handoff ok → ``complete``；仅有自述文本 →
    ``pending_verify``；两者皆空 → ``none``。
    """
    if has_real_error_frame(error_frames):
        return {"state": NONE, "evidence": [], "mark": ""}
    evidence = []
    if has_structured_delivery(structured_output):
        evidence.append("structured_delivery")
    if next_step_advanced(structured_output, agent_type):
        evidence.append("next_step")
    if str(handoff_status or "").strip().lower() == STATUS_OK:
        evidence.append("handoff")
    if evidence:
        return {"state": COMPLETE, "evidence": evidence,
                "mark": EXIT_CODE_IGNORED_MARK}
    if str(result_text or "").strip() or (isinstance(structured_output, dict)
                                          and structured_output):
        return {"state": PENDING_VERIFY, "evidence": [], "mark": AWAITING_VERIFY_MARK}
    return {"state": NONE, "evidence": [], "mark": ""}


def completion_failure_info(verdict: dict) -> dict:
    """把完成证据判定落成 failure_info 标记（不改变既有 status 枚举）。"""
    state = str((verdict or {}).get("state") or "")
    if state not in (COMPLETE, PENDING_VERIFY):
        return {}
    return {
        "completion_evidence": state,
        "evidence": list((verdict or {}).get("evidence") or []),
        "exit_code_ignored_with_completion_evidence": state == COMPLETE,
        "awaiting_verify": state == PENDING_VERIFY,
    }


def completion_error_entry(verdict: dict) -> dict:
    """agent_tasks.errors 结构化标记，便于按 code 聚合与任务详情可见。"""
    state = str((verdict or {}).get("state") or "")
    if state not in (COMPLETE, PENDING_VERIFY):
        return {}
    return {
        "error_code": (EXIT_CODE_IGNORED_MARK if state == COMPLETE
                       else AWAITING_VERIFY_MARK),
        "completion_evidence": state,
        "evidence": list((verdict or {}).get("evidence") or []),
    }
