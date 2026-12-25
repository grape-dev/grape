from __future__ import annotations

import base64
import hashlib
import hmac
import os
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone, timedelta

_TOKEN_PREFIX = "tkh1"
_RANDOM_TOKEN_PREFIX = "sk-grape-"


def is_ticket(value: str) -> bool:
    return bool(value) and (value.startswith(_TOKEN_PREFIX)
                            or value.startswith(_RANDOM_TOKEN_PREFIX))


def _token_ttl() -> int:
    from src.kernel.llm_ticket_ttl import llm_ticket_ttl_seconds
    return llm_ticket_ttl_seconds()


_LLM_TOKEN_PURPOSE = "LLM 代理票据签名密钥必须独立于用户 JWT 密钥"

_MATERIAL_CACHE_MAX = 16
_MATERIAL_KEY = tuple[str, str, str, str, str]
_MATERIAL_VALUE = tuple[tuple[tuple[str, str], ...], str, str]
_material_cache: "OrderedDict[_MATERIAL_KEY, _MATERIAL_VALUE]" = OrderedDict()
_material_cache_lock = threading.Lock()


def reset_material_cache() -> None:
    with _material_cache_lock:
        _material_cache.clear()


def _prod_forbidden_reasons() -> str:
    from src.kernel.security_config import dev_envelope_forbidden_reasons
    return "; ".join(dev_envelope_forbidden_reasons())


def _validate_material_if_prod(entries: list[tuple[str, str]]) -> bool:
    from src.kernel.security_config import secret_material_error
    weak = [(subject, secret) for subject, secret in entries if len(secret) < 32]
    reuse = [(subject, secret_material_error(secret, subject, _LLM_TOKEN_PURPOSE))
             for subject, secret in entries]
    reuse = [(subject, err) for subject, err in reuse if err]
    if not weak and not reuse:
        return True
    forbidden = _prod_forbidden_reasons()
    if not forbidden:
        return False
    if weak:
        subject, _secret = weak[0]
        raise RuntimeError(
            f"{subject} 过短：生产判据命中时必须 ≥32 字符"
            f"（生产判据：{forbidden}）。请配置 ≥32 字符且与 JWT_SECRET 不同的密钥。")
    subject, err = reuse[0]
    if subject == "GRAPE_LLM_TOKEN_SECRET":
        if "jwt.secret_keys" in err:
            raise RuntimeError(
                "GRAPE_LLM_TOKEN_SECRET 不得与 security.json jwt.secret_keys 中的密钥相同"
                f"（生产判据：{forbidden}）：LLM 代理票据签名密钥必须独立于 JWT 签名密钥。")
        raise RuntimeError(
            "GRAPE_LLM_TOKEN_SECRET 不得与 JWT_SECRET 相同（生产判据命中："
            f"{forbidden}）：LLM 代理票据签名密钥必须独立于 JWT 签名密钥。")
    raise RuntimeError(f"{err}（生产判据：{forbidden}）")


def _config_pool() -> tuple[dict[str, str], str]:
    from src.kernel.security_config import (
        get_llm_broker_kid_current, get_llm_broker_secret_keys, parse_secret_pool)
    raw = get_llm_broker_secret_keys()
    if not raw:
        return {}, ""
    pool, err = parse_secret_pool(raw, "llm_broker.secret_keys")
    if err:
        raise RuntimeError(f"LLM broker 票据密钥池配置非法：{err}")
    kid_current = get_llm_broker_kid_current()
    if not kid_current or kid_current not in pool:
        raise RuntimeError(
            "llm_broker.kid_current 未配置或不在 llm_broker.secret_keys 中："
            "轮换池必须显式指定当前签发 kid")
    return pool, kid_current


def _material_key() -> _MATERIAL_KEY:
    from src.kernel.security_config import (
        get_jwt_secret_keys, get_llm_broker_kid_current, get_llm_broker_secret_keys)
    return (
        get_llm_broker_secret_keys(),
        get_llm_broker_kid_current(),
        (os.environ.get("GRAPE_LLM_TOKEN_SECRET") or "").strip(),
        os.environ.get("JWT_SECRET", "") or "",
        get_jwt_secret_keys(),
    )


def _resolve_material() -> tuple[dict[str, str], str, str]:
    key = _material_key()
    with _material_cache_lock:
        hit = _material_cache.get(key)
        if hit is not None:
            _material_cache.move_to_end(key)
            pool_items, kid_current, env_secret = hit
            return dict(pool_items), kid_current, env_secret

    pool, kid_current = _config_pool()
    env_secret = key[2]
    entries: list[tuple[str, str]] = []
    if pool:
        entries.extend(
            (f"llm_broker.secret_keys[{kid}]", secret) for kid, secret in pool.items())
    if env_secret:
        entries.append(("GRAPE_LLM_TOKEN_SECRET", env_secret))
    cacheable = _validate_material_if_prod(entries)
    if entries and cacheable:
        with _material_cache_lock:
            _material_cache[key] = (tuple(pool.items()), kid_current, env_secret)
            _material_cache.move_to_end(key)
            while len(_material_cache) > _MATERIAL_CACHE_MAX:
                _material_cache.popitem(last=False)
    return pool, kid_current, env_secret


def _dev_derived_secret() -> bytes:
    _forbidden = _prod_forbidden_reasons()
    if _forbidden:
        raise RuntimeError(
            "GRAPE_LLM_TOKEN_SECRET 未配置：LLM 代理票据签名密钥不得再从 credential keyring 派生"
            f"（生产判据命中：{_forbidden}）。请在 configs/security.json 配置 llm_broker.secret_keys + "
            "kid_current 轮换池，或在**签发/校验票据的进程**（服务端 API 与 llm_proxy；远程 worker "
            "不需要）显式配置 GRAPE_LLM_TOKEN_SECRET。")
    from src.domains.mgmt.auth import credential_crypto as _cc
    kid, key = _cc._ensure_signable_key()
    return hashlib.sha256(f"llm-token:{kid}".encode() + key).digest()


def shared_secret() -> bytes:
    return _token_secret()


def _token_secret() -> bytes:
    pool, kid_current, env_secret = _resolve_material()
    if pool:
        return pool[kid_current].encode()
    if env_secret:
        return env_secret.encode()
    return _dev_derived_secret()


def shared_verify_secrets() -> list[bytes]:
    pool, _kid_current, env_secret = _resolve_material()
    candidates: list[bytes] = []
    for secret in pool.values():
        encoded = secret.encode()
        if encoded not in candidates:
            candidates.append(encoded)
    if env_secret:
        encoded = env_secret.encode()
        if encoded not in candidates:
            candidates.append(encoded)
    if not candidates:
        candidates.append(_dev_derived_secret())
    return candidates


def _b64u(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def _b64u_dec(s: str) -> str:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad).decode()


def _sign(secret: bytes, task_id: str, backend_name: str, exp: int) -> str:
    msg = f"{_TOKEN_PREFIX}|{task_id}|{backend_name}|{exp}".encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def _build_token(task_id: str, backend_name: str, exp: int) -> str:
    sig = _sign(_token_secret(), task_id, backend_name, exp)
    return f"{_TOKEN_PREFIX}.{_b64u(task_id)}.{_b64u(backend_name)}.{exp}.{sig}"


def _verify_local(token: str) -> tuple[str, str]:
    parts = token.split(".")
    if len(parts) != 5 or parts[0] != _TOKEN_PREFIX:
        raise TokenError("Invalid proxy token format")
    try:
        task_id = _b64u_dec(parts[1])
        backend_name = _b64u_dec(parts[2])
        exp = int(parts[3])
    except (ValueError, UnicodeDecodeError):
        raise TokenError("Invalid proxy token payload")
    if time.time() > exp:
        raise TokenExpiredError("Proxy token expired")
    signature = parts[4]
    for secret in shared_verify_secrets():
        if hmac.compare_digest(_sign(secret, task_id, backend_name, exp), signature):
            return task_id, backend_name
    raise TokenError("Invalid proxy token signature")

from src.kernel.config import log


class TokenIssueError(Exception):
    pass


class TokenError(Exception):
    pass


class TokenExpiredError(TokenError):
    pass


class TokenManager:

    def __init__(self, db=None, db_lock=None):
        self._db = db
        self._lock = db_lock

    def _get_db(self):
        if self._db is not None and self._lock is not None:
            return self._db, self._lock
        from src.kernel.session_manager import db, db_lock
        return db, db_lock

    def issue(self, task_id: str, backend_name: str) -> str:
        _ttl = _token_ttl()
        _exp = int(time.time()) + _ttl
        return _build_token(task_id, backend_name, _exp)

    def verify(self, token: str) -> tuple[str, str]:
        task_id, backend_name = _verify_local(token)
        try:
            from src.domains.runtime import llm_broker_revocations as _rev
            if _rev.is_revoked(task_id):
                raise TokenError("Proxy token revoked (revocation list)")
            return task_id, backend_name
        except TokenError:
            raise
        except Exception as _e:
            log.error(f"verify proxy token: revocation lookup failed: {_e}")
            raise TokenError("revocation lookup failed") from _e

    def revoke(self, task_id: str) -> None:
        try:
            from src.domains.runtime import llm_broker_revocations as _rev
            _rev.revoke_task(task_id)
        except Exception as e:
            log.error(f"revoke proxy token failed: {e}")
            raise
        try:
            from src.domains.runtime import llm_broker_tokens as _tokens
            _tokens.revoke_task(task_id)
        except Exception as e:
            log.error(f"revoke random-token mapping failed: {e}")
            raise


_token_manager = TokenManager()


def issue_proxy_token(task_id: str, backend_name: str) -> str:
    try:
        return _token_manager.issue(task_id, backend_name)
    except TokenIssueError:
        raise
    except RuntimeError as e:
        raise TokenIssueError(str(e)) from e


def revoke_proxy_token(task_id: str) -> None:
    _token_manager.revoke(task_id)


def verify_proxy_token(token: str) -> tuple[str, str]:
    try:
        return _token_manager.verify(token)
    except RuntimeError as e:
        raise TokenError(str(e)) from e
