from __future__ import annotations

import hashlib
import os
import threading
import time

from src.kernel.config import log

#: 缓存有效期（秒）。令牌轮换/换人后即使未过期，也会因指纹变化自动重解析。
_TTL_DEFAULT = 3600

_cache: dict = {}
_locks: dict = {}
_guard = threading.Lock()
_calls = 0


class CloneIdentityError(RuntimeError):

    def __init__(self, provider: str, reason: str, detail: str = ""):
        self.provider = provider
        self.reason = reason
        super().__init__(f"{provider}: 无法从令牌解析账号名（{reason}）"
                         + (f": {detail}" if detail else ""))


def _ttl() -> int:
    try:
        return max(0, int(os.environ.get("GRAPE_CLONE_LOGIN_TTL_S", _TTL_DEFAULT)))
    except Exception:  # noqa: BLE001 - 配置写错不该影响 clone
        return _TTL_DEFAULT


def token_fingerprint(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()[:32]


def _key(provider: str, token: str) -> str:
    return f"{(provider or '').strip().lower()}:{token_fingerprint(token)}"


def _lock_for(key: str) -> threading.Lock:
    with _guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.Lock()
        return lock


def _fetch_login(provider: str, token: str) -> str:
    global _calls
    from src.domains.mgmt.public import create_provider

    _calls += 1
    try:
        info = create_provider(provider).verify_token(token)
    except Exception as exc:  # noqa: BLE001 - 上游异常一律归为 token_rejected/lookup_failed
        text = str(exc or "")
        reason = ("token_rejected"
                  if any(s in text for s in ("401", "403", "Unauthorized", "Forbidden", "invalid"))
                  else "lookup_failed")
        raise CloneIdentityError(provider, reason, text[:200]) from exc
    if not isinstance(info, dict):
        raise CloneIdentityError(provider, "no_login", f"verify_token 返回 {type(info).__name__}")
    login = str(info.get("login") or info.get("username") or info.get("name") or "").strip()
    if not login:
        raise CloneIdentityError(provider, "no_login", "上游 /user 未返回 login/username")
    return login


def resolve_login(provider: str, token: str, *, use_cache: bool = True) -> str:
    token = (token or "").strip()
    if not token:
        raise CloneIdentityError(provider, "empty_token")
    key = _key(provider, token)
    ttl = _ttl()
    if use_cache and ttl > 0:
        hit = _cache.get(key)
        if hit and hit[1] > time.time():
            return hit[0]
    with _lock_for(key):
        if use_cache and ttl > 0:
            hit = _cache.get(key)
            if hit and hit[1] > time.time():
                return hit[0]
        login = _fetch_login(provider, token)
        if ttl > 0:
            _cache[key] = (login, time.time() + ttl)
        log.info(f"clone_identity: {provider} token→login 解析成功（login={login}）")
        return login


def invalidate(provider: str, token: str = "") -> None:
    if token:
        _cache.pop(_key(provider, token), None)
        return
    prefix = f"{(provider or '').strip().lower()}:"
    for k in [k for k in list(_cache) if k.startswith(prefix)]:
        _cache.pop(k, None)


def cache_stats() -> dict:
    now = time.time()
    alive = sum(1 for _login, exp in list(_cache.values()) if exp > now)
    return {"entries": len(_cache), "alive": alive, "calls": _calls, "ttl": _ttl()}


def username_for_token(provider: str, token: str, repo_key: str = "") -> "tuple[str, str]":
    from src.domains.runtime.vcs import clone_endpoint as ce

    scheme = ce.clone_auth(provider)
    if scheme != "basic_password":
        return ce.clone_username_source(provider, repo_key)[0], "scheme_const"
    return ce.clone_username_source(provider, repo_key, token)