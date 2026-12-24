
AUTOPILOT_STATE_OK = ""

AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION = "blocked_empty_instruction"

AUTOPILOT_STATE_BLOCKED_PAYLOAD = "blocked_payload"

AUTOPILOT_STATE_BLOCKED_PAYLOAD_REPEAT = "blocked_payload_repeat"

AUTOPILOT_EMPTY_INSTRUCTION_REASON = AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION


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
