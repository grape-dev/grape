from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger(__name__)

METRIC = "grape_credential_health_total"

HEALTH_OK = "ok"
HEALTH_EXPIRED = "expired"
HEALTH_DENIED = "denied"
HEALTH_EXPIRING = "expiring_soon"
HEALTH_UNKNOWN = "unknown"
HEALTH_OTHER = "other"

HEALTHS = (HEALTH_OK, HEALTH_EXPIRED, HEALTH_DENIED, HEALTH_EXPIRING,
           HEALTH_UNKNOWN, HEALTH_OTHER)

_ALIASES = {"valid": HEALTH_OK}

_LABEL_MAX_LEN = 32
_REPO_LABEL_MAX_LEN = 191

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        for inst in _INSTALLS:
            try:
                if inst["registry"] is registry:
                    return False
            except Exception:
                continue
        try:
            from prometheus_client import Counter
        except ImportError:
            return False
        try:
            counter = Counter(
                METRIC,
                "Push credential health observations (Issue #6677)",
                ("provider", "health"),
                registry=registry,
            )
        except ValueError:
            return False
        _INSTALLS.append({"registry": registry, "counter": counter})
        return True


def reset_for_tests() -> None:
    with _LOCK:
        _INSTALLS.clear()


def _norm_health(health: Any) -> str:
    h = str(health or "").strip().lower()
    h = _ALIASES.get(h, h)
    return h if h in HEALTHS else HEALTH_OTHER


def _norm_provider(provider: Any) -> str:
    p = str(provider or "").strip().lower()
    if not p or len(p) > _LABEL_MAX_LEN or not p.isascii():
        return "other"
    return p


def record(provider: Any = "", health: Any = "") -> None:
    p = _norm_provider(provider)
    h = _norm_health(health)
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["counter"].labels(provider=p, health=h).inc()
        except (ValueError, TypeError, AttributeError, RuntimeError) as e:
            log.debug(f"credential_health metric inc skipped: {e}")
