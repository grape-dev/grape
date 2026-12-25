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
    if not isinstance(structured_output, dict):
        return False
    return bool(structured_output.get("actions")
                and structured_output.get("conclusion"))


def next_step_advanced(structured_output, agent_type: str = "") -> bool:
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
    state = str((verdict or {}).get("state") or "")
    if state not in (COMPLETE, PENDING_VERIFY):
        return {}
    return {
        "error_code": (EXIT_CODE_IGNORED_MARK if state == COMPLETE
                       else AWAITING_VERIFY_MARK),
        "completion_evidence": state,
        "evidence": list((verdict or {}).get("evidence") or []),
    }
