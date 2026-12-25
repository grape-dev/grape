from __future__ import annotations

from typing import Any


_CHECK: Any = None
_INSTALL_REGISTRY: Any = None

OUTCOME_PROMOTED = "promoted"
OUTCOME_PROBE_FAILED = "probe_failed"


def install(registry: Any) -> None:
    global _CHECK, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _CHECK is not None:
        return
    try:
        _new_check = Counter(
            "grape_issue_entry_check_total",
            "Issue entry semantic check outcomes (Issue #5302).",
            ["outcome"],
            registry=registry,
        )
    except ValueError:
        return
    _CHECK = _new_check
    _INSTALL_REGISTRY = registry


def record(outcome: str = OUTCOME_PROMOTED) -> None:
    if _CHECK is None:
        return
    try:
        _CHECK.labels(outcome=str(outcome or "unknown")).inc()
    except (ValueError, KeyError, AttributeError):
        return
