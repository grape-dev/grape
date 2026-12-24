from __future__ import annotations

import hashlib
import os
import time

from src.kernel.config import log
from src.kernel.ttl_cache import TTLCache

DEFAULT_TTL_SECONDS = 1800
_TTL_SOURCE_TTL = 30.0
_ttl_memo: tuple[float, int] = (0.0, DEFAULT_TTL_SECONDS)


def _meta_ttl() -> str:
    try:
        from src.domains.mgmt.user import db as _user_db

        return _user_db.get_meta_value("create_spaces_cache_ttl_seconds") or ""
    except Exception as e:
        log.debug(f"create-targets: meta ttl read failed: {e}")
        return ""


def _resolve_ttl() -> int:
    global _ttl_memo
    now = time.time()
    if now - _ttl_memo[0] < _TTL_SOURCE_TTL:
        return _ttl_memo[1]
    raw = _meta_ttl()
    if str(raw).strip() == "":
        raw = os.environ.get("GRAPE_CREATE_SPACES_CACHE_TTL_SECONDS", "")
    try:
        ttl = int(str(raw).strip()) if str(raw).strip() != "" else DEFAULT_TTL_SECONDS
    except (TypeError, ValueError):
        log.warning(f"create-targets: 非法缓存 TTL={raw!r}，按默认 {DEFAULT_TTL_SECONDS}s")
        ttl = DEFAULT_TTL_SECONDS
    ttl = max(0, ttl)
    _ttl_memo = (now, ttl)
    return ttl


def _token_fingerprint(api_token: str) -> str:
    return hashlib.sha256((api_token or "").encode()).hexdigest()[:16]


_CACHE = TTLCache("vcs_create_targets", _resolve_ttl)


def _collect(provider: str, api_token: str) -> dict:
    from src.domains.mgmt.vcs import create_provider

    p = create_provider(provider)
    login = ""
    try:
        login = str(p.get_user_login(api_token) or "")
    except Exception as e:
        log.warning(f"create-targets: 取登录名失败 ({provider}): {e}")
    try:
        spaces = p.list_create_spaces(api_token) if api_token else []
    except Exception as e:
        log.warning(f"create-targets: 列空间失败 ({provider}): {e}")
        spaces = []
    if not spaces and api_token:
        try:
            from src.domains.mgmt.user import namespaces as _user_ns
            refs = _user_ns.list_namespaces(provider, api_token, {"login": login})
            spaces = [{"path": str(ref.path), "name": str(ref.name or ref.path),
                       "kind": str(ref.kind)} for ref in refs if str(ref.path or "")]
        except Exception as e:
            log.warning(f"create-targets: 组织清单兜底失败 ({provider}): {e}")
    if login:
        spaces = [s for s in spaces if str(s.get("path") or "") != login]
    return {"provider": provider, "personal_login": login, "spaces": spaces}


def create_targets(provider: str, api_token: str) -> dict:
    key = f"{provider}:{_token_fingerprint(api_token)}"
    return _CACHE.get_or_compute(key, lambda: _collect(provider, api_token))


def invalidate(provider: str = "") -> int:
    return _CACHE.invalidate(f"{provider}:" if provider else "")


def stats() -> dict:
    return _CACHE.stats()
