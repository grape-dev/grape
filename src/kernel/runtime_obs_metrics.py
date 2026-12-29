"""Prometheus metrics for issue intake / upstream repo probe / pr base guard.

Issue #7713/#7714 A13: new runtime modules must expose metrics (not just logs)
for observability — upstream repo unavailability, issue intake merge/autoclose,
and PR base guard rejections.
"""
from __future__ import annotations

from typing import Any

_INSTALL_REGISTRY: Any = None
_UPSTREAM_PROBE: Any = None
_UPSTREAM_UNAVAILABLE: Any = None
_INTAKE_MERGE: Any = None
_INTAKE_AUTOCLOSE: Any = None
_PR_BASE_REJECTED: Any = None
_NPM_REGISTRY_PROBE: Any = None


def install(registry: Any) -> None:
    global _INSTALL_REGISTRY, _UPSTREAM_PROBE, _UPSTREAM_UNAVAILABLE
    global _INTAKE_MERGE, _INTAKE_AUTOCLOSE, _PR_BASE_REJECTED
    global _NPM_REGISTRY_PROBE
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _UPSTREAM_PROBE is not None:
        return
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
    except ValueError:
        pass
    _INSTALL_REGISTRY = registry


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
