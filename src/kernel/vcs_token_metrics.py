"""VCS credential auth-failure counters by channel and status (Issue #7455).

The three-state rollout (``legacy | dual | short``) decides whether to advance by
comparing 401/403 rates per credential channel, so failures must be attributed to
the channel that carried the request instead of one shared bucket:

    grape_vcs_token_auth_failures_total{channel, status}

- ``cli_session``: session token rejected in the git proxy / credential exchange;
- ``askpass_short``: short-lived ``gcred_`` one-shot credential rejected;
- ``legacy_env``: long-lived platform credential rejected during git operations.

Layer constraints (same as ``session_scope_metrics``): kernel does not import
domains; the insight domain owns the registry and calls ``install(registry)`` at
startup, and every ``record_*`` call is a no-op until then so worker packages
without ``prometheus_client`` can still import this module.
"""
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
# Run-scoped cumulative counts, independent of the Prometheus registry. The worker
# process has no /metrics endpoint and never calls install(), so the counter is only
# observable by carrying these counts back through the heartbeat (see
# insight/observability/vcs_token_legacy.py). Kept for every channel; the heartbeat
# only persists legacy_env, which is the one attributed to worker-side git operations.
_COUNTS: dict[tuple[str, str], int] = {}


def install(registry: Any) -> bool:
    with _LOCK:
        for inst in _INSTALLS:
            if inst["registry"] is registry:
                return False
        try:
            from prometheus_client import Counter
        except ImportError:  # pragma: no cover
            return False
        try:
            counter = Counter(
                METRIC,
                "VCS credential 401/403 auth failures by credential channel "
                "(Issue #7455).",
                ("channel", "status"),
                registry=registry,
            )
        except ValueError:  # pragma: no cover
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
        except Exception as e:  # noqa: BLE001
            log.debug(f"vcs_token metric inc skipped: {e}")


def legacy_snapshot() -> dict[str, int]:
    """legacy_env cumulative 401/403 counts for the heartbeat.

    Keys match the runtime_credentials columns written by the heartbeat route, so a
    worker without /metrics still reports the legacy channel baseline.
    """
    with _LOCK:
        return {
            "vcs_legacy_auth_failures_401": int(_COUNTS.get((CHANNEL_LEGACY_ENV, STATUS_401), 0)),
            "vcs_legacy_auth_failures_403": int(_COUNTS.get((CHANNEL_LEGACY_ENV, STATUS_403), 0)),
        }


def record_auth_failure_safe(channel: Any, status: Any) -> None:
    """Best-effort variant for request paths: metrics must never fail the call."""
    try:
        record_auth_failure(channel, status)
    except Exception as e:  # noqa: BLE001
        log.debug(f"vcs_token metric record skipped: {e}")
