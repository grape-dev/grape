"""Prometheus metrics for issue intake / upstream repo probe / pr base guard.

Issue #7713/#7714 A13: new runtime modules must expose metrics (not just logs)
for observability — upstream repo unavailability, issue intake merge/autoclose,
and PR base guard rejections.
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("devops-bot")

_INSTALL_REGISTRY: Any = None
_UPSTREAM_PROBE: Any = None
_UPSTREAM_UNAVAILABLE: Any = None
_INTAKE_MERGE: Any = None
_INTAKE_AUTOCLOSE: Any = None
_PR_BASE_REJECTED: Any = None
_NPM_REGISTRY_PROBE: Any = None
_BRANCH_GUARD_PR_QUERY: Any = None
_BROWSER_DEPENDENCY_PROBE: Any = None
_BROWSER_CACHE_RESOLVE: Any = None
_ENGINE_FAILURE_CLASSIFIED: Any = None
_ENGINE_ANOMALY: Any = None
_ENGINE_FAILOVER: Any = None

_DELIVERY_MODE_RESOLVED: Any = None
_TASK_VERDICT_COUNTER: Any = None
_VCS_READBACK_CACHE: Any = None
_VCS_READBACK_DEADLINE: Any = None
_VCS_READBACK_DURATION: Any = None
_BROADCAST_ADMISSION: Any = None

_DELIVERY_MODES = frozenset({
    "code_pr", "workspace_artifact", "manual_publish",
    "deferred_pr", "dispatch_only",
})
_DELIVERY_OUTCOMES = frozenset({"resolved", "default", "error"})
_VERDICT_LABELS = frozenset({
    "blocked", "fail", "pass", "pass_with_mustfix",
    "skipped", "infra_error", "policy_blocked", "",
})
_VERDICT_OUTCOMES = frozenset({"declared", "not_blocked", "error"})
_VCS_CACHES = frozenset({"issue_readback", "ref_404"})
_VCS_CACHE_OUTCOMES = frozenset({
    "hit", "miss", "store", "negative", "expired", "invalidated",
})
_VCS_DEADLINE_OUTCOMES = frozenset({"ok", "timeout", "error"})
_BROADCAST_OUTCOMES = frozenset({"admit", "reject"})
_BROADCAST_REASONS = frozenset({
    "broadcast_disabled", "selector", "role", "scope",
    "capability", "offline", "stale", "ok",
})

_PR_QUERY_OUTCOMES = frozenset({
    "ok", "error", "cache_hit", "cache_stale_fallback", "retry",
})
_PR_QUERY_REASON_CODES = frozenset({
    "dependency-timeout", "dependency-unavailable", "runtime-error",
})
_BROWSER_CACHE_SOURCES = frozenset({"existing", "workspace", "local", "default"})
_BROWSER_FRAMEWORKS = frozenset({"playwright", "puppeteer"})
_ENGINE_FAILURE_CATEGORIES = frozenset({
    "", "engine_crash", "model_stream_anomaly", "prompt_param_error",
})
_ENGINE_FAILURE_ACTIONS = frozenset({
    "", "redispatch_other_runtime", "retry_once", "fail_fast",
})
_ENGINE_FAILURE_REASONS = frozenset({
    "", "crash_signal", "truncated_output", "state_db_corrupt",
    "prompt_param_error", "no_output_crash", "empty_output",
})
_ENGINE_ANOMALY_KINDS = frozenset({
    "session_retry", "session_retry_result", "abrupt_retry",
    "abrupt_retry_result", "invalid_completion_retry",
    "invalid_completion_retry_result", "invalid_completion_no_retry",
    "empty_stderr", "engine_failure", "termination",
})
_ENGINE_FAILOVER_OUTCOMES = frozenset({
    "requeued", "exhausted", "already_requeued", "not_backend",
})


def _bounded(value: Any, allowed: frozenset, default: str = "other") -> str:
    text = str(value or "")
    return text if text in allowed else default


def install(registry: Any) -> bool:
    global _INSTALL_REGISTRY, _UPSTREAM_PROBE, _UPSTREAM_UNAVAILABLE
    global _INTAKE_MERGE, _INTAKE_AUTOCLOSE, _PR_BASE_REJECTED
    global _NPM_REGISTRY_PROBE
    global _BRANCH_GUARD_PR_QUERY, _BROWSER_DEPENDENCY_PROBE
    global _BROWSER_CACHE_RESOLVE, _ENGINE_FAILURE_CLASSIFIED
    global _ENGINE_ANOMALY, _ENGINE_FAILOVER
    global _DELIVERY_MODE_RESOLVED, _TASK_VERDICT_COUNTER
    global _VCS_READBACK_CACHE, _VCS_READBACK_DEADLINE, _VCS_READBACK_DURATION
    global _BROADCAST_ADMISSION
    try:
        from prometheus_client import Counter, Histogram
    except ImportError:
        return False

    if _INSTALL_REGISTRY is registry and _UPSTREAM_PROBE is not None:
        return True
    try:
        _UPSTREAM_PROBE = Counter(
            "grape_upstream_repo_probe_total",
            "Upstream repo reachability probes (git ls-remote HEAD).",
            ["repo_key", "outcome"], registry=registry)
        _UPSTREAM_UNAVAILABLE = Counter(
            "grape_upstream_repo_unavailable_total",
            "Upstream repo confirmed unavailable (403/404/VCS_ISSUE_MISSING).",
            ["repo_key", "reason"], registry=registry)
        _INTAKE_MERGE = Counter(
            "grape_issue_intake_merge_total",
            "Issue intake: incoming ticket merged into existing issue.",
            ["repo_key"], registry=registry)
        _INTAKE_AUTOCLOSE = Counter(
            "grape_issue_intake_autoclose_total",
            "Issue intake: process issue auto-closed on PR terminal state.",
            ["repo_key", "terminal_state"], registry=registry)
        _PR_BASE_REJECTED = Counter(
            "grape_pr_base_work_branch_rejected_total",
            "PR base work branch mismatch rejections (Issue #7714).",
            ["repo_key"], registry=registry)
        _NPM_REGISTRY_PROBE = Counter(
            "grape_npm_registry_probe_total",
            "npm registry reachability probes (Issue #7735).",
            ["outcome"], registry=registry)
        _BRANCH_GUARD_PR_QUERY = Counter(
            "grape_branch_guard_pr_query_total",
            "Branch guard PR state queries (PR #5206 A13).",
            ["outcome", "reason_code", "cache_hit"], registry=registry)
        _BROWSER_DEPENDENCY_PROBE = Counter(
            "grape_browser_dependency_probe_total",
            "Browser dependency probes for task workspaces (PR #5206 A13).",
            ["node_modules", "playwright", "browser_source"], registry=registry)
        _BROWSER_CACHE_RESOLVE = Counter(
            "grape_browser_cache_resolve_total",
            "Browser cache path resolution outcomes (PR #5206 A13).",
            ["framework", "source"], registry=registry)
        _ENGINE_FAILURE_CLASSIFIED = Counter(
            "grape_engine_failure_classified_total",
            "Engine failure classifications (PR #5206 A13).",
            ["category", "action", "reason"], registry=registry)
        _ENGINE_ANOMALY = Counter(
            "grape_engine_anomaly_total",
            "Engine anomaly diagnostics recorded (PR #5206 A13).",
            ["backend", "kind"], registry=registry)
        _ENGINE_FAILOVER = Counter(
            "grape_engine_failover_total",
            "Engine crash / backend failover decisions (PR #5206 A13).",
            ["outcome", "engine_crash"], registry=registry)
        _DELIVERY_MODE_RESOLVED = Counter(
            "grape_runtime_delivery_mode_resolved_total",
            "Delivery mode resolution outcomes by mode and outcome.",
            ["mode", "outcome"], registry=registry)
        _TASK_VERDICT_COUNTER = Counter(
            "grape_runtime_task_verdict_total",
            "Task verdict outcomes by verdict and outcome.",
            ["verdict", "outcome"], registry=registry)
        _VCS_READBACK_CACHE = Counter(
            "grape_runtime_vcs_readback_cache_total",
            "VCS readback cache outcomes by cache and outcome.",
            ["cache", "outcome"], registry=registry)
        _VCS_READBACK_DEADLINE = Counter(
            "grape_runtime_vcs_readback_deadline_total",
            "VCS readback deadline outcomes.",
            ["outcome"], registry=registry)
        _VCS_READBACK_DURATION = Histogram(
            "grape_runtime_vcs_readback_duration_seconds",
            "VCS readback lookup duration in seconds.",
            registry=registry)
        _BROADCAST_ADMISSION = Counter(
            "grape_runtime_broadcast_admission_total",
            "Broadcast admission outcomes by outcome and reason.",
            ["outcome", "reason"], registry=registry)
    except ValueError:
        pass
    _INSTALL_REGISTRY = registry
    return True


def reset_for_tests() -> None:
    global _INSTALL_REGISTRY, _UPSTREAM_PROBE, _UPSTREAM_UNAVAILABLE
    global _INTAKE_MERGE, _INTAKE_AUTOCLOSE, _PR_BASE_REJECTED
    global _NPM_REGISTRY_PROBE
    global _BRANCH_GUARD_PR_QUERY, _BROWSER_DEPENDENCY_PROBE
    global _BROWSER_CACHE_RESOLVE, _ENGINE_FAILURE_CLASSIFIED
    global _ENGINE_ANOMALY, _ENGINE_FAILOVER
    global _DELIVERY_MODE_RESOLVED, _TASK_VERDICT_COUNTER
    global _VCS_READBACK_CACHE, _VCS_READBACK_DEADLINE, _VCS_READBACK_DURATION
    global _BROADCAST_ADMISSION
    _INSTALL_REGISTRY = None
    _UPSTREAM_PROBE = None
    _UPSTREAM_UNAVAILABLE = None
    _INTAKE_MERGE = None
    _INTAKE_AUTOCLOSE = None
    _PR_BASE_REJECTED = None
    _NPM_REGISTRY_PROBE = None
    _BRANCH_GUARD_PR_QUERY = None
    _BROWSER_DEPENDENCY_PROBE = None
    _BROWSER_CACHE_RESOLVE = None
    _ENGINE_FAILURE_CLASSIFIED = None
    _ENGINE_ANOMALY = None
    _ENGINE_FAILOVER = None
    _DELIVERY_MODE_RESOLVED = None
    _TASK_VERDICT_COUNTER = None
    _VCS_READBACK_CACHE = None
    _VCS_READBACK_DEADLINE = None
    _VCS_READBACK_DURATION = None
    _BROADCAST_ADMISSION = None


def record_upstream_probe(repo_key: str, outcome: str) -> None:
    if _UPSTREAM_PROBE is not None:
        try:
            _UPSTREAM_PROBE.labels(repo_key=repo_key, outcome=outcome).inc()
        except Exception:
            pass


def record_upstream_unavailable(repo_key: str, reason: str) -> None:
    if _UPSTREAM_UNAVAILABLE is not None:
        try:
            _UPSTREAM_UNAVAILABLE.labels(repo_key=repo_key, reason=reason).inc()
        except Exception:
            pass


def record_intake_merge(repo_key: str) -> None:
    if _INTAKE_MERGE is not None:
        try:
            _INTAKE_MERGE.labels(repo_key=repo_key).inc()
        except Exception:
            pass


def record_intake_autoclose(repo_key: str, terminal_state: str) -> None:
    if _INTAKE_AUTOCLOSE is not None:
        try:
            _INTAKE_AUTOCLOSE.labels(repo_key=repo_key, terminal_state=terminal_state).inc()
        except Exception:
            pass


def record_pr_base_rejected(repo_key: str) -> None:
    if _PR_BASE_REJECTED is not None:
        try:
            _PR_BASE_REJECTED.labels(repo_key=repo_key).inc()
        except Exception:
            pass


def record_npm_registry_probe(outcome: str) -> None:
    if _NPM_REGISTRY_PROBE is not None:
        try:
            _NPM_REGISTRY_PROBE.labels(outcome=outcome).inc()
        except Exception:
            pass


def _inc(counter: Any, **labels: str) -> None:
    if counter is None:
        return
    try:
        if labels:
            counter.labels(**labels).inc()
        else:
            counter.inc()
    except Exception as exc:
        log.debug("runtime obs metric inc skipped: %s", type(exc).__name__)


def record_branch_guard_pr_query(outcome: str, reason_code: str = "",
                                 cache_hit: bool = False) -> None:
    _inc(
        _BRANCH_GUARD_PR_QUERY,
        outcome=_bounded(outcome, _PR_QUERY_OUTCOMES),
        reason_code=_bounded(reason_code, _PR_QUERY_REASON_CODES, "none"),
        cache_hit="true" if cache_hit else "false",
    )


def record_browser_dependency_probe(node_modules: str, playwright: str,
                                    browser_source: str) -> None:
    _inc(
        _BROWSER_DEPENDENCY_PROBE,
        node_modules=_bounded(node_modules, frozenset({"present", "missing"})),
        playwright=_bounded(playwright, frozenset({"present", "missing"})),
        browser_source=_bounded(browser_source, _BROWSER_CACHE_SOURCES),
    )


def record_browser_cache_resolve(framework: str, source: str) -> None:
    _inc(
        _BROWSER_CACHE_RESOLVE,
        framework=_bounded(framework, _BROWSER_FRAMEWORKS),
        source=_bounded(source, _BROWSER_CACHE_SOURCES),
    )


def record_engine_failure_classified(category: str, action: str,
                                     reason: str) -> None:
    _inc(
        _ENGINE_FAILURE_CLASSIFIED,
        category=_bounded(category, _ENGINE_FAILURE_CATEGORIES, "none"),
        action=_bounded(action, _ENGINE_FAILURE_ACTIONS, "none"),
        reason=_bounded(reason, _ENGINE_FAILURE_REASONS, "none"),
    )


def record_engine_anomaly(backend: str, kind: str) -> None:
    _inc(
        _ENGINE_ANOMALY,
        backend=_bounded(backend, frozenset({
            "opencode", "claude", "codex", "hermes", "atomcode", "aishell",
            "acp", "opencode_acp",
        })),
        kind=_bounded(kind, _ENGINE_ANOMALY_KINDS),
    )


def record_engine_failover(outcome: str, engine_crash: bool) -> None:
    _inc(
        _ENGINE_FAILOVER,
        outcome=_bounded(outcome, _ENGINE_FAILOVER_OUTCOMES),
        engine_crash="true" if engine_crash else "false",
    )


def record_delivery_mode(mode: Any, outcome: Any) -> None:
    _inc(
        _DELIVERY_MODE_RESOLVED,
        mode=_bounded(mode, _DELIVERY_MODES, "unknown"),
        outcome=_bounded(outcome, _DELIVERY_OUTCOMES, "error"),
    )


def record_task_verdict(verdict: Any, outcome: Any) -> None:
    _inc(
        _TASK_VERDICT_COUNTER,
        verdict=_bounded(verdict, _VERDICT_LABELS, "unknown"),
        outcome=_bounded(outcome, _VERDICT_OUTCOMES, "error"),
    )


def record_vcs_cache(cache: Any, outcome: Any) -> None:
    _inc(
        _VCS_READBACK_CACHE,
        cache=_bounded(cache, _VCS_CACHES, "unknown"),
        outcome=_bounded(outcome, _VCS_CACHE_OUTCOMES, "invalidated"),
    )


def record_vcs_deadline(outcome: Any) -> None:
    _inc(
        _VCS_READBACK_DEADLINE,
        outcome=_bounded(outcome, _VCS_DEADLINE_OUTCOMES, "error"),
    )


def observe_vcs_readback_duration(seconds: float) -> None:
    if _VCS_READBACK_DURATION is None:
        return
    try:
        s = max(0.0, float(seconds))
        _VCS_READBACK_DURATION.observe(s)
    except (TypeError, ValueError) as exc:
        log.debug("runtime obs vcs_duration observe skipped: %s", type(exc).__name__)


def record_broadcast_admission(outcome: Any, reason: Any) -> None:
    _inc(
        _BROADCAST_ADMISSION,
        outcome=_bounded(outcome, _BROADCAST_OUTCOMES, "reject"),
        reason=_bounded(reason, _BROADCAST_REASONS, "unknown"),
    )
