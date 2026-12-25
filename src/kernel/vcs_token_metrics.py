from __future__ import annotations

import threading
from typing import Any

from src.kernel.config import log

METRIC = "grape_vcs_token_auth_failures_total"

CHANNEL_CLI_SESSION = "cli_session"
CHANNEL_ASKPASS_SHORT = "askpass_short"
CHANNEL_LEGACY_ENV = "legacy_env"
CHANNELS = (CHANNEL_CLI_SESSION, CHANNEL_ASKPASS_SHORT, CHANNEL_LEGACY_ENV)

STATUS_401 = "401"
STATUS_403 = "403"
STATUSES = (STATUS_401, STATUS_403)

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []
_COUNTS: dict[tuple[str, str], int] = {}


def install(registry: Any) -> bool:
    with _LOCK:
        for inst in _INSTALLS:
            if inst["registry"] is registry:
                return False
        try:
            from prometheus_client import Counter
        except ImportError:
            return False
        try:
            counter = Counter(
                METRIC,
                "VCS credential 401/403 auth failures by credential channel "
                "(Issue #7455).",
                ("channel", "status"),
                registry=registry,
            )
        except ValueError:
            return False
        _INSTALLS.append({"registry": registry, "counter": counter})
        return True


def reset_for_tests() -> None:
    with _LOCK:
        _INSTALLS.clear()
        _COUNTS.clear()


def _norm_channel(channel: Any) -> str:
    c = str(channel or "").strip().lower()
    return c if c in CHANNELS else "other"


def _norm_status(status: Any) -> str:
    s = str(status or "").strip()
    return s if s in STATUSES else "other"


def record_auth_failure(channel: Any, status: Any) -> None:
    c = _norm_channel(channel)
    s = _norm_status(status)
    with _LOCK:
        _COUNTS[(c, s)] = _COUNTS.get((c, s), 0) + 1
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["counter"].labels(channel=c, status=s).inc()
        except Exception as e:
            log.debug(f"vcs_token metric inc skipped: {e}")


def legacy_snapshot() -> dict[str, int]:
    with _LOCK:
        return {
            "vcs_legacy_auth_failures_401": int(_COUNTS.get((CHANNEL_LEGACY_ENV, STATUS_401), 0)),
            "vcs_legacy_auth_failures_403": int(_COUNTS.get((CHANNEL_LEGACY_ENV, STATUS_403), 0)),
        }


def record_auth_failure_safe(channel: Any, status: Any) -> None:
    try:
        record_auth_failure(channel, status)
    except Exception as e:
        log.debug(f"vcs_token metric record skipped: {e}")
