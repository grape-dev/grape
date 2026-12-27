from __future__ import annotations

import os
import threading

from src.kernel.config import log

MODE_ENV = "GRAPE_VCS_TOKEN_MODE"
MODE_LEGACY = "legacy"
MODE_DUAL = "dual"
MODE_SHORT = "short"
MODES = (MODE_LEGACY, MODE_DUAL, MODE_SHORT)

_WARN_LOCK = threading.Lock()
_INVALID_WARNED: set[str] = set()


def resolve_vcs_token_mode(env: dict | None = None) -> str:
    raw = None
    if env is not None and MODE_ENV in env:
        raw = env.get(MODE_ENV)
    elif MODE_ENV in os.environ:
        raw = os.environ.get(MODE_ENV)
    if raw is None:
        return MODE_LEGACY
    norm = str(raw).strip().lower()
    if norm in MODES:
        return norm
    with _WARN_LOCK:
        first = norm not in _INVALID_WARNED
        if first:
            _INVALID_WARNED.add(norm)
    if first:
        log.warning(
            f"{MODE_ENV}={raw!r} invalid; falling back to {MODE_LEGACY} "
            f"(allowed: {', '.join(MODES)})"
        )
    return MODE_LEGACY


def reset_mode_warnings_for_tests() -> None:
    with _WARN_LOCK:
        _INVALID_WARNED.clear()
