from __future__ import annotations

import threading

from src.kernel.config import log

_refresh_locks: "dict[tuple, threading.Lock]" = {}
_locks_guard = threading.Lock()


def _lock_for(user_id: str, provider: str) -> threading.Lock:
    key = (user_id, provider)
    with _locks_guard:
        if key not in _refresh_locks:
            _refresh_locks[key] = threading.Lock()
        return _refresh_locks[key]


def is_invalid_grant_error(err_text: str) -> bool:
    t = (err_text or "").lower()
    return "invalid_grant" in t or " (400)" in t or "http 400" in t


def oauth_401_retry(user_id: str, provider: str, current_token: str, api_call,
                    result_extractor=None) -> tuple:
    first = api_call(current_token)
    status = (result_extractor(first) if result_extractor else first)
    if status != 401:
        return first, False

    from src.domains.mgmt.public import _has_refresh_token
    if not _has_refresh_token(user_id, provider):
        log.warning(f"401 on PAT-type credential (no refresh, P-6③): "
                    f"user={user_id} provider={provider}")
        return first, False

    lock = _lock_for(user_id, provider)
    with lock:
        from src.api.deps import _try_refresh_user_token
        new_token = _try_refresh_user_token(user_id, provider)
        if not new_token:
            err_text = str(first)
            if is_invalid_grant_error(err_text):
                log.warning(f"401 + invalid_grant → credential invalidation flow: "
                            f"user={user_id} provider={provider}")
                _mark_credential_expired(user_id, provider)
            return first, False

    second = api_call(new_token)
    status2 = (result_extractor(second) if result_extractor else second)
    if status2 == 401:
        log.warning(f"401 persists after forced refresh (single retry exhausted, P-6①): "
                    f"user={user_id} provider={provider}")
    return second, True


def _mark_credential_expired(user_id: str, provider: str) -> None:
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_xp
    _mg_xp = _mgmt_lib_xp(foreign_only=True)
    if _mg_xp is not None:
        try:
            from src.kernel import cross_write as _xw_xp
            _res_xp = _xw_xp.submit(
                "mgmt", "external_identity_expire",
                _xw_xp.unique_key(f"ext-ident-expired:{user_id}:{provider}"),
                {"grape_user_id": str(user_id), "provider": provider},
                lambda: _mg_xp.mark_external_identity_expired(str(user_id), provider))
            if _res_xp.get("status") == "failed":
                log.warning(f"mark credential expired queued for retry: {_res_xp.get('error')}")
            else:
                log.info(f"credential marked expired (status=4): user={user_id} provider={provider}")
            return
        except Exception as e:  # noqa: BLE001
            log.warning(f"mark credential expired lib path failed, fallback to owner primitive: {e}")
    try:
        from src.domains.mgmt import public as _mgmt_public_xp
        _mgmt_public_xp.mark_external_identity_expired_any(str(user_id), provider)
        log.info(f"credential marked expired (status=4): user={user_id} provider={provider}")
    except Exception as e:
        log.warning(f"mark credential expired failed: {e}")
