import hashlib
import os
import time
import logging
import secrets
import threading
from functools import lru_cache
from jose import jwt, JWTError



JWT_SECRET = os.environ.get("JWT_SECRET", "")
JWT_ALGORITHM = "HS256"






ADMIN_SCOPE_PWD_CHANGE = "pwd_change"


def is_restricted_admin_scope(scope: str | None) -> bool:
    return bool(scope)



_DEFAULT_SECRET = ""



from src.kernel.security_config import (
    get_jwt_secret_keys, get_jwt_kid_current, is_production,
    get_admin_jwt_secret_keys, get_admin_jwt_kid_current, parse_secret_pool,
    admin_jwt_config_error,
    secret_material_error,
)

_log = logging.getLogger("devops-bot")


_POOL_SNAPSHOT = (get_jwt_secret_keys(), get_jwt_kid_current())
_SECRET_KEYS_RAW, JWT_KID_CURRENT = _POOL_SNAPSHOT

def _parse_secret_keys(raw: str) -> dict:
    result = {}
    if not raw:
        return result
    for pair in raw.split(","):
        pair = pair.strip()
        if ":" in pair:
            kid, secret = pair.split(":", 1)
            kid = kid.strip()
            secret = secret.strip()
            if kid and secret:
                result[kid] = secret
    return result


def _evaluate_user_pool(raw: str, kid_current: str) -> tuple[dict[str, str], str, str, str]:
    raw = raw or ""
    kid_current = kid_current or ""
    if not raw and not kid_current:
        return {}, "", "", ""
    if not raw:
        return {}, "", "", "jwt.kid_current 已配置但 jwt.secret_keys 为空：无法从轮换池签发"
    pool, err = parse_secret_pool(raw, "jwt.secret_keys")
    if err:
        return {}, "", "", err
    if not kid_current:
        return pool, "", "", "jwt.kid_current 未配置：jwt.secret_keys 轮换池必须指定当前签发 kid"
    if kid_current not in pool:
        return pool, "", "", f"jwt.kid_current 不在 jwt.secret_keys 中：{kid_current}"
    for entry_kid, entry_secret in pool.items():
        if len(entry_secret) < 32:
            return pool, "", "", f"jwt.secret_keys[{entry_kid}] 过短（至少 32 字符）"
    return pool, kid_current, pool[kid_current], ""



_SECRET_KEYS, _SIGNING_KID, _SIGNING_SECRET, _USER_POOL_ERROR = _evaluate_user_pool(
    _SECRET_KEYS_RAW, JWT_KID_CURRENT)


ACCESS_TOKEN_TTL = 15 * 60       
REFRESH_TOKEN_TTL = 7 * 24 * 3600  
REFRESH_MAX_LIFETIME = 30 * 24 * 3600  


_INSECURE_SECRETS = {"", "grape-dev-secret-change-in-production", "change-me-in-production", "grape-dev"}


_DEV_EPHEMERAL_SECRET = ""

ALLOW_LEGACY_NOKID_ENV = "JWT_ALLOW_LEGACY_NOKID"
_LEGACY_NOKID_FALLBACK_COUNT = 0


def _allow_legacy_nokid() -> bool:
    return os.environ.get(ALLOW_LEGACY_NOKID_ENV, "").strip().lower() in ("1", "true", "yes", "on")


_POOL_LOCK = threading.RLock()


def _refresh_user_pool() -> bool:
    global _POOL_SNAPSHOT, _SECRET_KEYS_RAW, JWT_KID_CURRENT, _USER_POOL_ERROR
    global _SECRET_KEYS, _SIGNING_KID, _SIGNING_SECRET
    current = (get_jwt_secret_keys(), get_jwt_kid_current())
    if current == _POOL_SNAPSHOT:
        return False
    with _POOL_LOCK:
        current = (get_jwt_secret_keys(), get_jwt_kid_current())
        if current == _POOL_SNAPSHOT:
            return False
        raw, kid_current = current
        keys, signing_kid, signing_secret, error = _evaluate_user_pool(raw, kid_current)
        _SECRET_KEYS_RAW = raw
        JWT_KID_CURRENT = kid_current
        _SECRET_KEYS = keys
        _SIGNING_KID = signing_kid
        _SIGNING_SECRET = signing_secret
        _USER_POOL_ERROR = error
        _POOL_SNAPSHOT = current
        return True


def user_pool_config_error() -> str:
    _refresh_user_pool()
    with _POOL_LOCK:
        return _USER_POOL_ERROR


def _user_prod_reasons() -> str:
    from src.kernel.security_config import dev_envelope_forbidden_reasons
    reasons = list(dev_envelope_forbidden_reasons())
    
    
    if is_production() and not any("env=production" in r for r in reasons):
        reasons.insert(0, "security.json env=production")
    return "; ".join(reasons)


def _is_strong_secret(secret: str) -> bool:
    return bool(secret) and secret not in _INSECURE_SECRETS and len(secret) >= 32


def _ensure_dev_ephemeral_secret() -> str:
    global _DEV_EPHEMERAL_SECRET
    if not _DEV_EPHEMERAL_SECRET:
        _DEV_EPHEMERAL_SECRET = secrets.token_urlsafe(48)
        _log.warning("JWT_SECRET 未配置：使用进程内随机密钥（仅开发/测试；生产环境必须配置 JWT_SECRET 或密钥池）")
    return _DEV_EPHEMERAL_SECRET


def validate_jwt_secret() -> bool:
    _refresh_user_pool()
    with _POOL_LOCK:
        if _USER_POOL_ERROR:
            return False
        if _SIGNING_SECRET and _SIGNING_KID:
            return True
        if _user_prod_reasons():
            return False
        if _is_strong_secret(JWT_SECRET):
            return True
        return True  


def _get_signing_secret() -> tuple[str, str]:
    _refresh_user_pool()
    with _POOL_LOCK:
        if _USER_POOL_ERROR:
            raise RuntimeError(f"用户 JWT 密钥池配置错误：{_USER_POOL_ERROR}")
        if _SIGNING_SECRET and _SIGNING_KID:
            return _SIGNING_SECRET, _SIGNING_KID
        reasons = _user_prod_reasons()
        if reasons:
            raise RuntimeError(
                "用户 JWT 密钥轮换池未配置：生产判据命中（" + reasons + "），无池时不得"
                "回退 JWT_SECRET 或开发随机密钥；请在 configs/security.json 配置 "
                "jwt.secret_keys 与 jwt.kid_current")
        if _is_strong_secret(JWT_SECRET):
            return JWT_SECRET, ""
        
        return _ensure_dev_ephemeral_secret(), ""


def _get_verify_secret(kid: str) -> str | None:
    global _LEGACY_NOKID_FALLBACK_COUNT
    _refresh_user_pool()
    with _POOL_LOCK:
        if kid:
            secret = _SECRET_KEYS.get(kid)
            if not secret:
                return None
            
            
            if _SECRET_KEYS_RAW and len(secret) < 32:
                return None
            return secret
        
        pool_configured = bool(_SECRET_KEYS_RAW or JWT_KID_CURRENT or _USER_POOL_ERROR)
        if pool_configured and _user_prod_reasons():
            if not _allow_legacy_nokid():
                return None
            if not _is_strong_secret(JWT_SECRET):
                return None
            _LEGACY_NOKID_FALLBACK_COUNT += 1
            _log.warning(
                "JWT_ALLOW_LEGACY_NOKID 已开启：无 kid 用户 token 回退 JWT_SECRET 验签"
                "（%s 次）", _LEGACY_NOKID_FALLBACK_COUNT)
            return JWT_SECRET
        if _is_strong_secret(JWT_SECRET):
            return JWT_SECRET
        if _user_prod_reasons():
            return None
        return _ensure_dev_ephemeral_secret()




_ADMIN_POOL_LABEL = "admin_jwt.secret_keys"
_ADMIN_SIGNING_PURPOSE = "管理员 token 必须使用与用户 JWT 无关的独立密钥"


def _admin_validate_signing_pool(entries: tuple[tuple[str, str], ...],
                                 kid_current: str) -> tuple[str, str, str]:
    pool = dict(entries)
    if not kid_current or kid_current not in pool:
        return "", "", ("admin_jwt.kid_current 未配置或不在 admin_jwt.secret_keys 中："
                        "轮换池必须显式指定当前签发 kid")
    for entry_kid, entry_secret in entries:
        if len(entry_secret) < 32:
            return "", "", f"admin_jwt.secret_keys[{entry_kid}] 过短（至少 32 字符）"
        mat_err = secret_material_error(
            entry_secret, f"admin_jwt.secret_keys[{entry_kid}]", _ADMIN_SIGNING_PURPOSE)
        if mat_err:
            return "", "", mat_err
    return kid_current, pool[kid_current], ""


def _admin_validate_env_key(env_secret: str) -> str:
    if len(env_secret) < 32:
        return "ADMIN_JWT_SECRET 过短（至少 32 字符）"
    return secret_material_error(env_secret, "ADMIN_JWT_SECRET", _ADMIN_SIGNING_PURPOSE)


def _admin_material_key() -> tuple[str, str]:
    return ((os.environ.get("JWT_SECRET", "") or "").strip(),
            get_jwt_secret_keys() or "")


@lru_cache(maxsize=16)
def _admin_pool_entries_cached(pool_raw: str) -> tuple[tuple[tuple[str, str], ...], str]:
    pool, err = parse_secret_pool(pool_raw, _ADMIN_POOL_LABEL)
    if err:
        return (), err
    return tuple(pool.items()), ""


@lru_cache(maxsize=16)
def _admin_signing_state_cached(pool_raw: str, kid_current: str,
                                jwt_secret_env: str, jwt_pool_raw: str) -> tuple[str, str, str]:
    entries, _parse_err = _admin_pool_entries_cached(pool_raw)
    return _admin_validate_signing_pool(entries, kid_current)


@lru_cache(maxsize=16)
def _admin_env_key_cached(env_secret: str, jwt_secret_env: str,
                          jwt_pool_raw: str) -> str:
    return _admin_validate_env_key(env_secret)


def _clear_admin_key_caches() -> None:
    _admin_pool_entries_cached.cache_clear()
    _admin_signing_state_cached.cache_clear()
    _admin_env_key_cached.cache_clear()
    _admin_runtime_config_error_cached.cache_clear()


def _admin_secret_pool() -> tuple[dict[str, str], str]:
    raw = get_admin_jwt_secret_keys()
    if not raw:
        return {}, ""
    entries, err = _admin_pool_entries_cached(raw)
    return dict(entries), err


def _admin_dev_secret() -> str:
    base = _get_signing_secret()[0]
    return hashlib.sha256(b"grape-admin-jwt:" + base.encode("utf-8")).hexdigest()


def _admin_prod_reasons() -> str:
    from src.kernel.security_config import dev_envelope_forbidden_reasons
    return "; ".join(dev_envelope_forbidden_reasons())


def _admin_runtime_inputs() -> tuple[str, str, str, str, str, str]:
    pool_raw = get_admin_jwt_secret_keys()
    kid_current = get_admin_jwt_kid_current()
    admin_env = (os.environ.get("ADMIN_JWT_SECRET") or "").strip()
    jwt_secret = (os.environ.get("JWT_SECRET") or "").strip()
    jwt_pool_raw = get_jwt_secret_keys()
    prod_reasons = "" if (pool_raw or admin_env) else _admin_prod_reasons()
    return pool_raw, kid_current, admin_env, jwt_secret, jwt_pool_raw, prod_reasons


@lru_cache(maxsize=64)
def _admin_runtime_config_error_cached(pool_raw: str, kid_current: str, admin_env: str,
                                       jwt_secret: str, jwt_pool_raw: str,
                                       prod_reasons: str) -> str:
    return admin_jwt_config_error(pool_raw, kid_current, admin_env,
                                  jwt_secret, jwt_pool_raw, prod_reasons)


def _admin_runtime_config_error() -> str:
    return _admin_runtime_config_error_cached(*_admin_runtime_inputs())


def _admin_signing_key() -> tuple[str, str]:
    pool_raw = get_admin_jwt_secret_keys()
    if pool_raw:
        _entries, parse_err = _admin_pool_entries_cached(pool_raw)
        if parse_err:
            raise RuntimeError(f"admin_jwt 配置无效：{parse_err}")
        kid, secret, signing_err = _admin_signing_state_cached(
            pool_raw, get_admin_jwt_kid_current() or "", *_admin_material_key())
        if signing_err:
            raise RuntimeError(signing_err)
        err = _admin_runtime_config_error()
        if err:
            raise RuntimeError(err)
        return secret, kid
    env_secret = (os.environ.get("ADMIN_JWT_SECRET") or "").strip()
    if env_secret:
        err = _admin_env_key_cached(env_secret, *_admin_material_key())
        if err:
            raise RuntimeError(err)
        err = _admin_runtime_config_error()
        if err:
            raise RuntimeError(err)
        return env_secret, ""
    err = _admin_runtime_config_error()
    if err:
        raise RuntimeError(err)
    return _admin_dev_secret(), ""


def _admin_verify_secret(kid: str) -> str | None:
    if kid:
        if not isinstance(kid, str):
            return None
        pool, err = _admin_secret_pool()
        if err:
            return None
        secret = pool.get(kid)
        if not secret or len(secret) < 32:
            return None
        if _admin_runtime_config_error():
            return None
        return secret
    env_secret = (os.environ.get("ADMIN_JWT_SECRET") or "").strip()
    if env_secret:
        if _admin_env_key_cached(env_secret, *_admin_material_key()):
            return None
        if _admin_runtime_config_error():
            return None
        return env_secret
    if _admin_runtime_config_error():
        return None
    if _admin_prod_reasons():
        return None
    return _admin_dev_secret()


def _admin_signing_secret() -> str:
    return _admin_signing_key()[0]


def create_access_token(user_id: str, username: str, token_version: int = 0,
                        login_provider: str = "", role: str = "", scope: str = "") -> str:
    if role == "admin":
        secret, kid = _admin_signing_key()
    else:
        secret, kid = _get_signing_secret()
    payload = {
        "sub": str(user_id),
        "username": username,
        "type": "access",
        "ver": token_version,
        "iat": int(time.time()),
        "exp": int(time.time()) + ACCESS_TOKEN_TTL,
    }
    if kid:
        payload["kid"] = kid
    if login_provider:
        payload["login_provider"] = login_provider
    if role:
        payload["role"] = role
    if scope:
        payload["scope"] = scope
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def create_refresh_token(user_id: str, username: str, token_version: int = 0,
                         max_exp: int = None, login_provider: str = "", role: str = "", scope: str = "") -> str:
    if role == "admin":
        secret, kid = _admin_signing_key()
    else:
        secret, kid = _get_signing_secret()
    now = int(time.time())
    if max_exp is None:
        
        max_exp = now + REFRESH_MAX_LIFETIME
    payload = {
        "sub": str(user_id),
        "username": username,
        "type": "refresh",
        "ver": token_version,
        "max_exp": max_exp,  
        "iat": now,
        "exp": now + REFRESH_TOKEN_TTL,  
    }
    if kid:
        payload["kid"] = kid
    if login_provider:
        payload["login_provider"] = login_provider
    if role:
        payload["role"] = role
    if scope:
        payload["scope"] = scope
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def verify_access_token(token: str) -> dict | None:
    try:
        
        unverified = jwt.get_unverified_claims(token)
        if unverified.get("role") == "admin":
            
            try:
                secret = _admin_verify_secret(unverified.get("kid", ""))
            except Exception:
                return None
        else:
            kid = unverified.get("kid", "")
            secret = _get_verify_secret(kid)
        if secret is None:
            return None
        payload = jwt.decode(token, secret, algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "access":
            return None
        return payload
    except (JWTError, ValueError, TypeError):
        return None


def verify_refresh_token(token: str) -> dict | None:
    try:
        unverified = jwt.get_unverified_claims(token)
        if unverified.get("role") == "admin":
            try:
                secret = _admin_verify_secret(unverified.get("kid", ""))
            except Exception:
                return None
        else:
            kid = unverified.get("kid", "")
            secret = _get_verify_secret(kid)
        if secret is None:
            return None
        payload = jwt.decode(token, secret, algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "refresh":
            return None
        
        max_exp = payload.get("max_exp")
        if max_exp and int(time.time()) > int(max_exp):
            return None  
        return payload
    except (JWTError, ValueError, TypeError):
        return None
