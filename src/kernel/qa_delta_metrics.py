"""Installable Prometheus collectors for inter-round QA PR delta evaluation.

Kernel holds the collectors because kernel cannot import domains (check-arch R1);
the insight observability registry calls ``install(registry)`` at startup.
Before installation every observe call is a no-op, and worker packages without
``prometheus_client`` still import this module cleanly.

Labels are bounded enumerations to keep Prometheus series cardinality fixed.
"""
from __future__ import annotations

import logging
import math
import threading
from typing import Any

_log = logging.getLogger("devops-bot")
_LOCK = threading.Lock()
_INSTALLS: list[dict[str, Any]] = []
_DEGRADED_WARNED = False

EVALUATE_TOTAL_METRIC = "grape_qa_pr_delta_evaluate_total"
EVALUATE_DURATION_METRIC = "grape_qa_pr_delta_evaluate_duration_seconds"
DISPATCH_TOTAL_METRIC = "grape_qa_pr_delta_dispatch_total"

EVALUATE_REASONS = (
    "same_base_exact_tree",
    "patch_identical_rebased",
    "patch_content_changed",
    "base_tip_moved",
    "empty_pr_diff",
    "git_timeout",
    "fingerprint_unavailable",
    "equivalence_error",
)
EVALUATE_OUTCOMES = ("ok", "timeout", "error")
DISPATCH_OUTCOMES = (
    "folded",
    "attached",
    "cleared",
    "skipped",
    "guard_error",
    "persist_failed",
)

_ERROR_REASONS = frozenset({"fingerprint_unavailable", "equivalence_error", "other"})


def install(registry: Any) -> bool:
    """Register QA PR delta metrics on a CollectorRegistry (idempotent)."""
    with _LOCK:
        if any(item["registry"] is registry for item in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Histogram
        except ImportError:  # pragma: no cover - worker packages may omit prometheus_client
            return False
        try:
            # Bucket edges adopt Prometheus client_python Histogram.DEFAULT_BUCKETS
            # (5ms..10s, standard baseline matching HTTP_REQUEST_DURATION and covering
            # measured 25-49ms cold-cache Git latency plus the 3.0s timeout budget;
            # documented in docs/pr-4343/pending-values.md).
            item = {
                "registry": registry,
                "evaluate_total": Counter(
                    EVALUATE_TOTAL_METRIC,
                    "Inter-round QA PR delta evaluations by classification reason.",
                    ("reason",),
                    registry=registry,
                ),
                "evaluate_duration": Histogram(
                    EVALUATE_DURATION_METRIC,
                    "Wall-clock duration in seconds of inter-round QA PR delta evaluation.",
                    ("outcome",),
                    buckets=Histogram.DEFAULT_BUCKETS,
                    registry=registry,
                ),
                "dispatch_total": Counter(
                    DISPATCH_TOTAL_METRIC,
                    "A2A QA dispatch inter-round delta orchestration outcomes.",
                    ("outcome",),
                    registry=registry,
                ),
            }
        except ValueError:  # pragma: no cover - duplicate registration on same registry
            return False
        _INSTALLS.append(item)
        return True


def uninstall(registry: Any) -> bool:
    """Remove a specific CollectorRegistry (used by isolated unit tests)."""
    with _LOCK:
        before = len(_INSTALLS)
        _INSTALLS[:] = [item for item in _INSTALLS if item["registry"] is not registry]
        return len(_INSTALLS) != before


def _bound(value: Any, allowed: tuple[str, ...]) -> str:
    text = str(value or "").strip().lower()
    return text if text in allowed else "other"


def _reason_to_outcome(reason: str) -> str:
    if reason == "git_timeout":
        return "timeout"
    if reason in _ERROR_REASONS:
        return "error"
    return "ok"


def _warn_once(op: str, exc: Exception) -> None:
    global _DEGRADED_WARNED
    with _LOCK:
        first = not _DEGRADED_WARNED
        _DEGRADED_WARNED = True
    if first:
        _log.warning("qa_delta_metrics %s degraded: %s", op, type(exc).__name__)


def observe_evaluate(reason: str, duration_s: float | None = None) -> None:
    """Record one PR patch equivalence / delta evaluation and its latency."""
    bounded_reason = _bound(reason, EVALUATE_REASONS)
    outcome = _reason_to_outcome(bounded_reason)
    safe_duration: float | None = None
    if duration_s is not None:
        try:
            parsed = float(duration_s)
            if math.isfinite(parsed):
                safe_duration = max(0.0, parsed)
        except (TypeError, ValueError):
            safe_duration = None
    with _LOCK:
        installs = list(_INSTALLS)
    for item in installs:
        try:
            item["evaluate_total"].labels(reason=bounded_reason).inc()
            if safe_duration is not None:
                item["evaluate_duration"].labels(outcome=outcome).observe(safe_duration)
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:
            _warn_once("observe_evaluate", exc)


def observe_dispatch(outcome: str) -> None:
    """Record one A2A QA reviewed-head / delta orchestration outcome."""
    bounded = _bound(outcome, DISPATCH_OUTCOMES)
    with _LOCK:
        installs = list(_INSTALLS)
    for item in installs:
        try:
            item["dispatch_total"].labels(outcome=bounded).inc()
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:
            _warn_once("observe_dispatch", exc)
