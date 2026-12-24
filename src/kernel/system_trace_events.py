
SYSTEM_TRACE_EVENT_TYPES = ("runtime_retry", "runtime_stalled", "runtime_blocked", "runtime_disposal")

TRACE_KIND_BY_EVENT_TYPE = {
    "runtime_retry": "retry",
    "runtime_stalled": "stalled",
    "runtime_blocked": "blocked",
    "runtime_disposal": "disposal",
}

TRACE_ACTOR = "grape-runtime"
TRACE_SOURCE = "system"


def is_system_trace_event(e) -> bool:
    if not isinstance(e, dict):
        return False
    if str(e.get("event_type") or "") not in SYSTEM_TRACE_EVENT_TYPES:
        return False
    return (
        str(e.get("actor") or "") == TRACE_ACTOR
        or str(e.get("source") or "") == TRACE_SOURCE
    )
