from __future__ import annotations

from typing import Any


_DB_ERROR: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    global _DB_ERROR, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _DB_ERROR is not None:
        return
    try:
        _new = Counter(
            "grape_scene_skill_scope_db_error_total",
            "scene_skill_scope lookup exceptions by effective policy (Issue #6795).",
            ["policy"],
            registry=registry,
        )
    except ValueError:
        return
    _DB_ERROR = _new
    _INSTALL_REGISTRY = registry


def record_db_error(policy: str) -> None:
    if _DB_ERROR is None:
        return
    try:
        _DB_ERROR.labels(policy=str(policy) if policy in ("deny", "allow")
                         else "deny").inc()
    except Exception:
        pass
