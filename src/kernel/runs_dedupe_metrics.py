from __future__ import annotations

from typing import Any


_RUNS: Any = None
_DEDUPE: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    global _RUNS, _DEDUPE, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _RUNS is not None:
        return
    try:
        _new_runs = Counter(
            "grape_runs_status_total",
            "GET /api/runs/{run_id} outcomes (Issue #4362).",
            ["outcome"],
            registry=registry,
        )
        _new_dedupe = Counter(
            "grape_pr_review_dedupe_total",
            "PR review fan-out dedupe guard claim outcomes (Issue #4385).",
            ["outcome"],
            registry=registry,
        )
    except ValueError:
        return
    _RUNS, _DEDUPE, _INSTALL_REGISTRY = _new_runs, _new_dedupe, registry


def runs_inc(outcome: str, n: int = 1) -> None:
    if _RUNS is not None:
        try:
            _RUNS.labels(outcome=outcome).inc(n)
        except Exception:
            pass


def dedupe_inc(outcome: str, n: int = 1) -> None:
    if _DEDUPE is not None:
        try:
            _DEDUPE.labels(outcome=outcome).inc(n)
        except Exception:
            pass
