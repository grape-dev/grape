from __future__ import annotations

import logging
import threading
from typing import Any

OPERATIONS_METRIC = "grape_agent_identity_operations_total"
DURATION_METRIC = "grape_agent_identity_operation_duration_seconds"

_log = logging.getLogger("devops-bot")
_LOCK = threading.Lock()
_INSTALLS: list[dict] = []
_PROVIDERS = frozenset({"gitcode", "github", "gitee", "gitlab"})
_OPERATIONS = frozenset({
    "inventory", "repair", "blocked", "ensure_bot_maintainer",
    "token_resolve", "credential_resolve", "auto_upgrade",
})


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Histogram
            counter = Counter(
                OPERATIONS_METRIC,
                "Agent identity operations by operation, outcome and provider.",
                ["operation", "outcome", "provider"],
                registry=registry,
            )
            histogram = Histogram(
                DURATION_METRIC,
                "Agent identity operation latency in seconds.",
                ["operation", "provider"],
                registry=registry,
            )
        except Exception as _e:
            _log.debug(f"agent_identity_metrics: install skipped: {_e}")
            return False
        _INSTALLS.append({
            "registry": registry, "counter": counter, "histogram": histogram,
        })
        return True


def _norm_provider(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return raw if raw in _PROVIDERS else "unknown"


def _norm_operation(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return raw if raw in _OPERATIONS else "other"


_OUTCOME_LABEL_MAX_CHARS_DEFAULT = 40


def _norm_outcome(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return "ok"
    try:
        import os
        max_chars = int(str(os.environ.get(
            "GRAPE_AGENT_IDENTITY_METRIC_LABEL_MAX_CHARS", "") or "").strip() or 0)
    except (TypeError, ValueError):
        max_chars = 0
    if max_chars <= 0:
        max_chars = _OUTCOME_LABEL_MAX_CHARS_DEFAULT
    return raw[:max_chars]


def observe(operation: Any, outcome: Any = "ok", provider: Any = "",
            elapsed: Any = None) -> None:
    op = _norm_operation(operation)
    out = _norm_outcome(outcome)
    prov = _norm_provider(provider)
    with _LOCK:
        installs = list(_INSTALLS)
    for inst in installs:
        try:
            inst["counter"].labels(
                operation=op, outcome=out, provider=prov).inc()
        except Exception as _e:
            _log.debug(f"agent_identity_metrics: counter inc failed: {_e}")
        if elapsed is not None:
            try:
                inst["histogram"].labels(
                    operation=op, provider=prov).observe(max(0.0, float(elapsed)))
            except Exception as _e:
                _log.debug(f"agent_identity_metrics: histogram observe failed: {_e}")
