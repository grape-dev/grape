from __future__ import annotations

STATE_PENDING = "pending"
STATE_FAILED = "failed"
STATE_READY = "ready"
_STATES = {STATE_PENDING, STATE_FAILED, STATE_READY}


def backoff(attempt: int, base: float = 30.0, cap: float = 3600.0) -> float:
    n = max(1, int(attempt))
    return min(float(cap), float(base) * (2 ** (n - 1)))


def transition(current: str, event: str) -> str:
    current = str(current or STATE_PENDING)
    if current not in _STATES:
        raise ValueError(f"unknown state: {current!r}")
    if event == "claim":
        return STATE_PENDING if current in (STATE_PENDING, STATE_FAILED) else current
    if event == "ready":
        return STATE_READY
    if event == "fail":
        return STATE_FAILED
    if event == "retry":
        return STATE_PENDING
    if event == "finish":
        return ""
    raise ValueError(f"unknown transition event: {event!r}")
