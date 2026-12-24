from __future__ import annotations

import logging
import threading
from typing import Any

REPO_IDENTITY_INVALID_METRIC = "grape_repo_identity_invalid_total"

_log = logging.getLogger("devops-bot")

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            counter = Counter(
                REPO_IDENTITY_INVALID_METRIC,
                "Injected REPO_FULL_NAME values rejected as not owner/name "
                "before derivation (Issue #7350).",
                ["source", "provider"],
                registry=registry,
            )
        except Exception as _e:
            _log.debug(f"repo_identity_metrics: install skipped: {_e}")
            return False
        _INSTALLS.append({"registry": registry, "counter": counter})
        return True


def _norm(value: Any, default: str) -> str:
    v = str(value or "").strip()
    return v if v else default


def record_invalid(source: str = "", provider: str = "", n: int = 1) -> None:
    source_label = _norm(source, "unknown")
    provider_label = _norm(provider, "gitcode")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["counter"].labels(
                    source=source_label, provider=provider_label).inc(n)
            except Exception as _e:
                _log.debug(f"repo_identity_metrics: counter inc failed: {_e}")
