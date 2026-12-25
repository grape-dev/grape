from __future__ import annotations

import threading
import time
from contextvars import ContextVar

NOTICE_TTL_SECONDS = 600.0

NOTICE_RECOVERY_TEXT = ("本次使用你的登录授权读取；你配置的 PAT 缺少该仓库的读权限，"
                        "建议重建带仓库权限的 PAT 或重新绑定登录授权。")

_current: ContextVar[dict | None] = ContextVar("grape_pat_fallback_notice", default=None)
_seen: dict[str, float] = {}
_lock = threading.Lock()
_SEEN_MAX = 5000


def reset_notice() -> None:
    _current.set(None)


def record_notice(user_id) -> None:
    _current.set({"user_id": str(user_id or "")})


def _prune(now: float) -> None:
    if len(_seen) <= _SEEN_MAX:
        return
    for key, ts in list(_seen.items()):
        if now - ts >= NOTICE_TTL_SECONDS:
            _seen.pop(key, None)
    while len(_seen) > _SEEN_MAX:
        _seen.pop(next(iter(_seen)), None)


def take_notice(user_id, provider: str, repo_key: str) -> dict | None:
    pending = _current.get()
    if not pending:
        return None
    _current.set(None)
    uid = str(user_id or pending.get("user_id") or "")
    key = f"{uid}|{provider}|{repo_key}"
    now = time.monotonic()
    with _lock:
        last = _seen.get(key)
        if last is not None and now - last < NOTICE_TTL_SECONDS:
            return None
        _seen.pop(key, None)
        _seen[key] = now
        _prune(now)
    return {
        "credential_source": "user",
        "credential_used": "oauth",
        "provider": provider,
        "repo_key": repo_key,
        "recovery": NOTICE_RECOVERY_TEXT,
    }


def _clear_seen_for_tests() -> None:
    with _lock:
        _seen.clear()
    _current.set(None)
