from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger(__name__)

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> None:
    with _LOCK:
        if any(item["registry"] is registry for item in _INSTALLS):
            return
        try:
            from prometheus_client import Counter
        except ImportError:
            return
        try:
            counter = Counter(
                "grape_agent_roles_alias_hits_total",
                "to_role legacy alias hits by alias and canonical role (Issue #7965).",
                ["alias", "role"],
                registry=registry,
            )
        except ValueError:
            return
        _INSTALLS.append({"registry": registry, "counter": counter})


def alias_hit_inc(alias: str, role: str) -> None:
    with _LOCK:
        counters = [item["counter"] for item in _INSTALLS]
    for counter in counters:
        try:
            counter.labels(alias=alias, role=role).inc()
        except Exception as exc:
            log.debug("agent_role metric inc skipped: %s", type(exc).__name__)