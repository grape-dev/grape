from __future__ import annotations

import logging
import math
import os

log = logging.getLogger(__name__)


def env_int(name: str, default: int, minimum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        log.warning("env %s=%r invalid int, fallback %r", name, raw, default)
        return default
    return max(minimum, v) if minimum is not None else v


def env_float(name: str, default: float, minimum: float | None = None) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        log.warning("env %s=%r invalid float, fallback %r", name, raw, default)
        return default
    if not math.isfinite(v):
        log.warning("env %s=%r non-finite float, fallback %r", name, raw, default)
        return default
    return max(minimum, v) if minimum is not None else v


def env_positive_float(name: str, default: float) -> float:
    v = env_float(name, default)
    if v > 0:
        return v
    raw = os.environ.get(name)
    if raw is not None and str(raw).strip() != "":
        log.warning("env %s=%r non-positive, fallback %r", name, raw, default)
    return default


def env_positive_int(name: str, default: int) -> int:
    v = env_int(name, default)
    if v > 0:
        return v
    raw = os.environ.get(name)
    if raw is not None and str(raw).strip() != "":
        log.warning("env %s=%r non-positive, fallback %r", name, raw, default)
    return default


def env_flag_on(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "on", "yes")
