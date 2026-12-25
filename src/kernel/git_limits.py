from __future__ import annotations

import math
import os

GRAPE_GIT_CLONE_TIMEOUT_ENV = "GRAPE_GIT_CLONE_TIMEOUT"

DEFAULT_GIT_CLONE_TIMEOUT = 600.0

GRAPE_GIT_CLONE_WATCHDOG_MARGIN_ENV = "GRAPE_GIT_CLONE_WATCHDOG_MARGIN"

_DEFAULT_WATCHDOG_MARGIN = 30.0


def _positive_seconds(raw) -> "float | None":
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return value if value > 0 else None


def resolve_clone_timeout(default: "float | None" = None) -> int:
    fallback = DEFAULT_GIT_CLONE_TIMEOUT if default is None else default
    value = _positive_seconds(os.environ.get(GRAPE_GIT_CLONE_TIMEOUT_ENV))
    return max(1, int(fallback if value is None else value))


def resolve_watchdog_margin() -> float:
    return (_positive_seconds(os.environ.get(GRAPE_GIT_CLONE_WATCHDOG_MARGIN_ENV))
            or _DEFAULT_WATCHDOG_MARGIN)


