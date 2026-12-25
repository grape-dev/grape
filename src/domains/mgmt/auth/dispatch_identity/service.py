from __future__ import annotations

import os
import threading
import time

from src.kernel.config import log
from src.domains.mgmt.auth.dispatch_identity.models import (
    DispatchIdentity, DispatchMode, IdentitySource)

try:
    from src.kernel.persistence.engine import DomainEngineUnavailable as _DSN_UNAVAILABLE
except Exception:
    class _DSN_UNAVAILABLE(RuntimeError):
        domain = ""

_warned_domains: "set[str]" = set()


def _warn_unavailable_once(exc: Exception) -> None:
    key = str(getattr(exc, "domain", "") or type(exc).__name__)
    if key in _warned_domains:
        return
    _warned_domains.add(key)
    log.warning(f"[dispatch-identity] account lookup degraded (once per domain): {exc}")


_INVALID_IDS = ("", "0", "none", "null", "undefined")
_MODE_ENV = "GRAPE_DISPATCH_USER_ID"
_cache: "dict[str, tuple[str, float]]" = {}
_cache_lock = threading.Lock()
_CACHE_MAX = 1024


def user_id_is_valid(value) -> bool:
    return str(value or "").strip().lower() not in _INVALID_IDS


def current_mode() -> DispatchMode:
    return DispatchMode.parse(os.environ.get(_MODE_ENV))


def _cache_ttl() -> float:
    try:
        return max(0.0, float(os.environ.get("GRAPE_IDENTITY_CACHE_TTL", "60") or 60))
    except ValueError:
        return 60.0


def _account_id_by_username(username: str) -> str:
    name = str(username or "").strip()
    if not name:
        return ""
    key = name.lower()
    now = time.monotonic()
    ttl = _cache_ttl()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[1] > now:
            return hit[0]
    uid = ""
    try:
        from src.domains.mgmt.user.account_session import account_session
        from src.kernel.persistence.repositories import AccountRepository

        with account_session() as session:
            account = AccountRepository().get_by_username(session, name)
            uid = str((account.id if account else "") or "")
    except _DSN_UNAVAILABLE as e:
        _warn_unavailable_once(e)
        return ""
    except Exception as e:
        log.debug(f"[dispatch-identity] account lookup failed name={name}: {e}")
        return ""
    if ttl > 0:
        with _cache_lock:
            if len(_cache) > _CACHE_MAX:
                _cache.clear()
            _cache[key] = (uid, now + ttl)
    return uid


def resolve_identity(*, task_user_id="", account_name="", actor_name="",
                     mode: "DispatchMode | None" = None) -> DispatchIdentity:
    resolved_mode = mode or current_mode()
    if resolved_mode is DispatchMode.OFF:
        return DispatchIdentity(account_name=str(account_name or ""), mode=resolved_mode)
    if user_id_is_valid(task_user_id):
        return DispatchIdentity(user_id=str(task_user_id).strip(), source=IdentitySource.TASK,
                                account_name=str(account_name or ""), mode=resolved_mode)
    for name, source in ((account_name, IdentitySource.ACCOUNT), (actor_name, IdentitySource.ACTOR)):
        uid = _account_id_by_username(name)
        if uid:
            return DispatchIdentity(user_id=uid, source=source,
                                    account_name=str(account_name or ""), mode=resolved_mode)
    return DispatchIdentity(account_name=str(account_name or ""), mode=resolved_mode)


def dispatch_identity(*, task_user_id="", account_name="", actor_name="") -> DispatchIdentity:
    ident = resolve_identity(task_user_id=task_user_id, account_name=account_name,
                             actor_name=actor_name)
    if ident.has_candidate:
        if ident.mode is DispatchMode.SHADOW:
            log.info(f"[dispatch-identity] would bind user_id={ident.user_id} "
                     f"source={ident.source.value} account={ident.account_name or '-'} "
                     f"actor={actor_name or '-'} (mode=shadow, 不生效；开 on 才写 task.user_id)")
        elif ident.mode is DispatchMode.ON:
            log.info(f"[dispatch-identity] bound user_id={ident.user_id} "
                     f"source={ident.source.value} account={ident.account_name or '-'}")
    return ident
