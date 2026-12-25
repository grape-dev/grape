from __future__ import annotations

import contextlib
import logging
import os
import threading

log = logging.getLogger(__name__)

_LOCK = threading.Lock()
_WRITER = None

KEYRING_LOCAL_ADMIN_ENV = "GRAPE_KEYRING_LOCAL_ADMIN"
KEYRING_LOCAL_ADMIN_VALUE = "1"
_LOCAL_ADMIN_ACTIVE = False


def set_local_admin_process(enabled: bool = True) -> None:
    global _LOCAL_ADMIN_ACTIVE
    _LOCAL_ADMIN_ACTIVE = bool(enabled)


def keyring_local_admin_enabled() -> bool:
    return (_LOCAL_ADMIN_ACTIVE
            and os.environ.get(KEYRING_LOCAL_ADMIN_ENV) == KEYRING_LOCAL_ADMIN_VALUE)


@contextlib.contextmanager
def local_admin_context():
    prev_env = os.environ.get(KEYRING_LOCAL_ADMIN_ENV)
    prev_active = _LOCAL_ADMIN_ACTIVE
    os.environ[KEYRING_LOCAL_ADMIN_ENV] = KEYRING_LOCAL_ADMIN_VALUE
    set_local_admin_process(True)
    try:
        yield
    finally:
        if prev_env is None:
            os.environ.pop(KEYRING_LOCAL_ADMIN_ENV, None)
        else:
            os.environ[KEYRING_LOCAL_ADMIN_ENV] = prev_env
        set_local_admin_process(prev_active)


def _clear_local_admin_after_fork() -> None:
    global _LOCAL_ADMIN_ACTIVE
    _LOCAL_ADMIN_ACTIVE = False


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_clear_local_admin_after_fork)


def strip_keyring_local_admin_env(env=None) -> dict:
    out = dict(os.environ if env is None else env)
    out.pop(KEYRING_LOCAL_ADMIN_ENV, None)
    return out


def register_writer(writer) -> None:
    global _WRITER
    with _LOCK:
        _WRITER = writer


def clear_writer_for_tests() -> None:
    global _WRITER
    with _LOCK:
        _WRITER = None


def emit(event_type: str, detail: dict | None = None, *,
         operator_id="0", user_id="0") -> None:
    with _LOCK:
        writer = _WRITER
    if writer is None:
        log.debug(f"security audit writer not registered, skip {event_type}")
        return
    try:
        writer(event_type, operator_id=operator_id, user_id=user_id,
               detail=dict(detail or {}))
    except Exception as e:
        log.warning(f"security audit emit failed ({event_type}): {e}")
