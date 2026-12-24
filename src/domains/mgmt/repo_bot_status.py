from __future__ import annotations

import os
import threading
import time

from src.kernel.config import log
from src.domains.mgmt.user.credential_health import BOT_STATUS_INACTIVE

STATUS_OK = "ok"
STATUS_INVALID = "invalid"
STATUS_UNKNOWN = "unknown"

BOT_TOKEN_INVALID_ERROR_CODE = "BOT_TOKEN_INVALID"
REBIND_URL = "/#settings"

_INVALID_STORED = BOT_STATUS_INACTIVE

_PROBE_TTL_SECONDS = float(os.environ.get("GRAPE_BOT_TOKEN_PROBE_TTL", "300"))
_PROBE_BACKOFF_SECONDS = float(os.environ.get("GRAPE_BOT_TOKEN_PROBE_BACKOFF", "60"))

_probe_cache: dict[str, dict] = {}
_probe_lock = threading.Lock()


def _stored_status(repo_key: str) -> str:
    if not repo_key:
        return ""
    try:
        from src.domains.mgmt.public import repo_bot_token_status_any
        return str(repo_bot_token_status_any(repo_key) or "").strip().lower()
    except Exception as e:
        log.debug(f"repo_bot_status: read status failed for {repo_key}: {e}")
        return ""


def _write_stored_status(repo_key: str, status: str) -> None:
    if not repo_key:
        return
    try:
        from src.domains.mgmt.public import set_repo_bot_token_status_any
        set_repo_bot_token_status_any(repo_key, status)
    except Exception as e:
        log.warning(f"repo_bot_status: write status failed for {repo_key}: {e}")


def is_invalid(repo_key: str) -> bool:
    return _stored_status(repo_key) in _INVALID_STORED


def record_invalid(repo_key: str) -> None:
    if not repo_key:
        return
    if _stored_status(repo_key) in _INVALID_STORED:
        return
    _write_stored_status(repo_key, STATUS_INVALID)
    _cache_put(repo_key, STATUS_INVALID, backoff=False)


def is_repo_bot_token(repo_key: str, token: str) -> bool:
    if not repo_key or not token:
        return False
    try:
        from src.kernel.repo_key import parse_repo_key
        _, owner, repo = parse_repo_key(repo_key)
        if not owner or not repo:
            return False
        from src.domains.mgmt.user.db import get_bot_token_by_repo
        return bool(get_bot_token_by_repo(owner, repo) == token)
    except Exception as e:
        log.debug(f"repo_bot_status: token identity check failed for {repo_key}: {e}")
        return False


def rebind_detail(message: str, *, error_code: str = BOT_TOKEN_INVALID_ERROR_CODE,
                  status: str = STATUS_INVALID, http_code: int = 401,
                  provider: str = "", has_bot_token: bool | None = None,
                  rebind_url: str = REBIND_URL, include_http_code: bool = True,
                  include_action: bool = True) -> dict:
    detail = {
        "error_code": error_code,
        "bot_token_status": status,
        "rebind_url": rebind_url,
        "message": message,
    }
    if include_http_code:
        detail["code"] = http_code
    if include_action:
        detail["action"] = "rebind_required"
    if provider:
        detail["provider"] = provider
    if has_bot_token is not None:
        detail["has_bot_token"] = has_bot_token
    return detail


def record_valid(repo_key: str) -> None:
    if not repo_key:
        return
    if _stored_status(repo_key) in _INVALID_STORED:
        _write_stored_status(repo_key, "")


def public_status(repo_key: str, has_token: bool) -> str:
    if is_invalid(repo_key):
        return STATUS_INVALID
    if not has_token:
        return STATUS_UNKNOWN
    return STATUS_OK


def _cache_put(repo_key: str, status: str, backoff: bool) -> None:
    now = time.time()
    with _probe_lock:
        _probe_cache[repo_key] = {
            "status": status,
            "ts": now,
            "backoff_until": now + _PROBE_BACKOFF_SECONDS if backoff else 0.0,
        }


def _cache_get(repo_key: str) -> str | None:
    now = time.time()
    with _probe_lock:
        ent = _probe_cache.get(repo_key)
        if not ent:
            return None
        if ent["status"] == STATUS_OK:
            if now - ent["ts"] <= _PROBE_TTL_SECONDS:
                return STATUS_OK
            _probe_cache.pop(repo_key, None)
            return None
        if ent["status"] == STATUS_UNKNOWN:
            if now < ent.get("backoff_until", 0.0):
                return STATUS_UNKNOWN
            _probe_cache.pop(repo_key, None)
            return None
    return None


def reset_probe_cache() -> None:
    with _probe_lock:
        _probe_cache.clear()


def _verify_token_live(provider: str, token: str) -> dict:
    from src.domains.mgmt.vcs.factory import create_provider
    return create_provider(provider).verify_token(token)


def probe_bot_token(provider: str, token: str, repo_key: str) -> str:
    if is_invalid(repo_key):
        return STATUS_INVALID
    cached = _cache_get(repo_key)
    if cached:
        return cached
    try:
        _verify_token_live(provider, token)
    except Exception as e:
        from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
        if extract_http_status_from_exc(e) == 401:
            record_invalid(repo_key)
            return STATUS_INVALID
        log.warning(f"repo_bot_status: probe non-401 for {repo_key}: {str(e)[:120]}")
        _cache_put(repo_key, STATUS_UNKNOWN, backoff=True)
        return STATUS_UNKNOWN
    record_valid(repo_key)
    _cache_put(repo_key, STATUS_OK, backoff=False)
    return STATUS_OK
