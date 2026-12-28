from __future__ import annotations

try:
    from prometheus_client import Counter
except Exception:
    from src.domains.insight.observability import Counter

ENGINE_EXIT_METRIC = "grape_runtime_engine_exit_total"

KINDS = ("killed", "crash", "other")

_counter = None


def install(registry) -> None:
    global _counter
    if _counter is not None:
        return
    _counter = Counter(
        ENGINE_EXIT_METRIC,
        "Engine non-zero exits classified by backend, agent type, kind and stderr state.",
        ["backend", "agent_type", "kind", "stderr_empty"],
        registry=registry,
    )


def record_engine_exit_metric(*, backend: str = "", agent_type: str = "",
                              kind: str = "", stderr_empty: bool = False) -> None:
    if _counter is None:
        return
    try:
        k = str(kind or "").strip().lower()
        if k not in KINDS:
            k = "other"
        _counter.labels(
            backend=str(backend or "").strip() or "unknown",
            agent_type=str(agent_type or "").strip() or "unknown",
            kind=k,
            stderr_empty="true" if stderr_empty else "false",
        ).inc()
    except Exception:
        return
