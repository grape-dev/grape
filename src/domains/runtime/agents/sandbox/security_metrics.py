from __future__ import annotations

import logging
import threading

log = logging.getLogger("devops-bot")

_BREAKER_OUTCOMES = frozenset({
    "alert", "trip", "kill_ok", "kill_fail", "revoke_ok", "revoke_fail",
})
_BUDGET_DIMENSIONS = frozenset({"requests", "stream_bytes", "tokens"})
_COUNTERS: dict[str, object | None] = {}
_COUNTERS_LOCK = threading.Lock()


def _counter(anchor: str, name: str, doc: str, labels):
    with _COUNTERS_LOCK:
        if anchor in _COUNTERS:
            existing = _COUNTERS[anchor]
            if existing is not None:
                return existing
        counter = None
        try:
            from src.domains.runtime.engine import obs_counter
            counter = obs_counter.register(anchor, name, doc, labels)
        except Exception as e:
            log.debug(f"security metric register skipped ({anchor}): {e}")
        if _COUNTERS.get(anchor) is not None:
            return _COUNTERS[anchor]
        _COUNTERS[anchor] = counter
        return counter


def record_breaker_event(outcome: str) -> None:
    value = outcome if outcome in _BREAKER_OUTCOMES else "other"
    counter = _counter(
        "runtime_security_event_total",
        "grape_runtime_security_event_total",
        "Runtime security circuit breaker events by outcome.",
        ("outcome",))
    if counter is None:
        return
    try:
        from src.domains.runtime.engine import obs_counter
        obs_counter.increment(counter, outcome=value)
    except Exception as e:
        log.debug(f"security breaker metric inc failed: {e}")


def record_budget_exceeded(dimension: str) -> None:
    value = dimension if dimension in _BUDGET_DIMENSIONS else "other"
    counter = _counter(
        "runtime_llm_budget_exceeded_total",
        "grape_runtime_llm_budget_exceeded_total",
        "Per-task LLM budget trips by dimension.",
        ("dimension",))
    if counter is None:
        return
    try:
        from src.domains.runtime.engine import obs_counter
        obs_counter.increment(counter, dimension=value)
    except Exception as e:
        log.debug(f"llm budget metric inc failed: {e}")
