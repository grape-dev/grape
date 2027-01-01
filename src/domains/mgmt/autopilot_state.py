
AUTOPILOT_STATE_OK = ""

AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION = "blocked_empty_instruction"

AUTOPILOT_STATE_BLOCKED_PAYLOAD = "blocked_payload"

AUTOPILOT_STATE_BLOCKED_PAYLOAD_REPEAT = "blocked_payload_repeat"

AUTOPILOT_EMPTY_INSTRUCTION_REASON = AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION

PAYLOAD_REJECTED_REASON_PREFIX = "payload_rejected:"
PAYLOAD_REPEAT_REASON_PREFIX = "payload_repeat_rejection:"


def payload_reason_with_kinds(state: str, kinds) -> str:
    joined = ",".join(str(kind).strip() for kind in kinds if str(kind).strip())
    if state == AUTOPILOT_STATE_BLOCKED_PAYLOAD:
        return PAYLOAD_REJECTED_REASON_PREFIX + joined
    return ""


def payload_kinds_from_reason(reason: str) -> list[str]:
    if not isinstance(reason, str):
        return []
    for prefix in (PAYLOAD_REJECTED_REASON_PREFIX, PAYLOAD_REPEAT_REASON_PREFIX):
        if reason.startswith(prefix):
            return [kind.strip()
                    for kind in reason[len(prefix):].split(",")
                    if kind.strip()]
    return []


def reason_for_state(state: str) -> str:
    if state == AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION:
        return AUTOPILOT_EMPTY_INSTRUCTION_REASON
    if state in (AUTOPILOT_STATE_BLOCKED_PAYLOAD, AUTOPILOT_STATE_BLOCKED_PAYLOAD_REPEAT):
        return state
    return ""


def dispatch_reason(instruction: str, state: str = "") -> str:
    if not (instruction or "").strip():
        return reason_for_state(state or AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION)
    return ""
