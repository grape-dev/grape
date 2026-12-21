"""admin token 使用独立签名密钥：JWT_SECRET 泄露不能伪造管理员 JWT。

管理员签名密钥与用户面同构：security.json ``admin_jwt.secret_keys`` + ``kid_current``
轮换池 > env ``ADMIN_JWT_SECRET``（无 kid 回退）> 开发/测试域分离哈希；池解析/校验
按原始配置值缓存，配置或 env 变化即失效。
"""
import hashlib
import time

import pytest
from jose import jwt as jose_jwt

from src.kernel.auth_sdk import jwt_utils as ju

_POOL_SECRET_A = "a" * 40
_POOL_SECRET_B = "b" * 40
_ENV_ADMIN_SECRET = "e" * 40


def _set_admin_config(monkeypatch, pool: str, kid_current: str):
    """把 security.json 的 admin_jwt 配置注入（_load 受控，不落盘）。"""
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_load", lambda: {
        "admin_jwt": {"secret_keys": pool, "kid_current": kid_current},
    })


@pytest.fixture(autouse=True)
def _reset_admin_key_cache():
    """管理端密钥缓存按原始值键控；逐用例清空，避免跨用例命中影响轮换/计数断言。"""
    ju._clear_admin_key_caches()
    yield
    ju._clear_admin_key_caches()


def _refresh_request(refresh_token: str):
    from starlette.requests import Request
    return Request({
        "type": "http", "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": "/api/admin/refresh",
        "raw_path": b"/api/admin/refresh", "root_path": "",
        "query_string": b"",
        "headers": [(b"cookie", f"refresh_token={refresh_token}".encode()),
                    (b"x-requested-with", b"XMLHttpRequest")],
        "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
    })


def test_admin_token_rejected_when_signed_with_normal_jwt_secret():
    secret, kid = ju._get_signing_secret()
    now = int(time.time())
    payload = {"sub": "1", "username": "admin", "type": "access", "ver": 1,
               "role": "admin", "iat": now, "exp": now + 900}
    if kid:
        payload["kid"] = kid
    forged = jose_jwt.encode(payload, secret, algorithm=ju.JWT_ALGORITHM)
    assert ju.verify_access_token(forged) is None


def test_admin_token_roundtrip_uses_admin_secret():
    token = ju.create_access_token("1", "admin", 1, role="admin")
    payload = ju.verify_access_token(token)
    assert payload and payload["role"] == "admin"
    assert ju.verify_access_token(ju.create_access_token("7", "u", 1)).get("role") != "admin"


def test_admin_refresh_token_rejected_when_signed_with_normal_jwt_secret():
    secret, kid = ju._get_signing_secret()
    now = int(time.time())
    payload = {"sub": "1", "username": "admin", "type": "refresh", "ver": 1,
               "role": "admin", "iat": now, "exp": now + 3600, "max_exp": now + 3600}
    if kid:
        payload["kid"] = kid
    forged = jose_jwt.encode(payload, secret, algorithm=ju.JWT_ALGORITHM)
    assert ju.verify_refresh_token(forged) is None


def test_admin_refresh_rejects_missing_account(monkeypatch):
    """账号已不存在：refresh 与 require_admin 同口径 fail-closed 401 USER_NOT_FOUND。"""
    from fastapi import HTTPException
    from starlette.responses import Response
    from src.domains.mgmt.admin import db as admin_db
    from src.domains.mgmt.admin.routes import admin_refresh

    token = ju.create_refresh_token("424242", "ghost", 0, role="admin")
    monkeypatch.setattr(admin_db, "get_admin_auth_state", lambda _uid: None)

    with pytest.raises(HTTPException) as ei:
        admin_refresh(_refresh_request(token), Response())

    assert ei.value.status_code == 401
    assert ei.value.detail["error_code"] == "USER_NOT_FOUND"


def test_admin_refresh_returns_503_when_auth_state_unavailable(monkeypatch):
    """查库异常：refresh 返回 503 ADMIN_AUTH_UNAVAILABLE（不回落成 401 或放行）。"""
    from fastapi import HTTPException
    from starlette.responses import Response
    from src.domains.mgmt.admin import db as admin_db
    from src.domains.mgmt.admin.routes import admin_refresh

    def _boom(_uid):
        raise RuntimeError("admin db unavailable")

    token = ju.create_refresh_token("424242", "admin", 0, role="admin")
    monkeypatch.setattr(admin_db, "get_admin_auth_state", _boom)

    with pytest.raises(HTTPException) as ei:
        admin_refresh(_refresh_request(token), Response())

    assert ei.value.status_code == 503
    assert ei.value.detail["error_code"] == "ADMIN_AUTH_UNAVAILABLE"


def test_admin_refresh_rejects_revoked_token_version(monkeypatch):
    """库内 token_version 已变：refresh 401 SESSION_EXPIRED，不续签。"""
    from fastapi import HTTPException
    from starlette.responses import Response
    from src.domains.mgmt.admin import db as admin_db
    from src.domains.mgmt.admin.routes import admin_refresh

    token = ju.create_refresh_token("424242", "admin", 3, role="admin")
    monkeypatch.setattr(admin_db, "get_admin_auth_state",
                        lambda _uid: {"token_version": 4, "username": "admin",
                                      "is_super": True})

    with pytest.raises(HTTPException) as ei:
        admin_refresh(_refresh_request(token), Response())

    assert ei.value.status_code == 401
    assert ei.value.detail["error_code"] == "SESSION_EXPIRED"


def test_admin_refresh_issues_username_from_db_state(monkeypatch):
    """库内 username 是权威值；刷新轮换后新 token 携带库内 username 与当前版本。"""
    from starlette.responses import Response
    from src.domains.mgmt.admin import db as admin_db
    from src.domains.mgmt.admin.routes import admin_refresh

    token = ju.create_refresh_token("424242", "stale-payload-name", 5, role="admin")
    monkeypatch.setattr(admin_db, "get_admin_auth_state",
                        lambda _uid: {"token_version": 5, "username": "db-name",
                                      "is_super": True})
    monkeypatch.setattr(admin_db, "admin_default_password_active", lambda _u: False)

    out = admin_refresh(_refresh_request(token), Response())

    payload = ju.verify_access_token(out["token"])
    assert payload["username"] == "db-name"
    assert payload["ver"] == 5
    assert "scope" not in payload


# ── admin_jwt 轮换池（与用户 JWT 同构）────────────────────────────────────

def test_admin_token_signed_with_config_pool_carries_kid(monkeypatch):
    """config 轮换池签发：access/refresh 带当前 kid 并可验签。"""
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    _set_admin_config(monkeypatch, f"k1:{_POOL_SECRET_A}", "k1")

    access = ju.create_access_token("1", "admin", 1, role="admin")
    payload = ju.verify_access_token(access)
    assert payload and payload["kid"] == "k1" and payload["role"] == "admin"

    refresh = ju.create_refresh_token("1", "admin", 1, role="admin")
    rp = ju.verify_refresh_token(refresh)
    assert rp and rp["kid"] == "k1" and rp["role"] == "admin"

    assert ju._admin_signing_key() == (_POOL_SECRET_A, "k1")
    assert ju._admin_signing_secret() == _POOL_SECRET_A, "兼容包装返回同一 secret"


def test_config_pool_takes_priority_over_env_admin_secret(monkeypatch):
    monkeypatch.setenv("ADMIN_JWT_SECRET", _ENV_ADMIN_SECRET)
    _set_admin_config(monkeypatch, f"k1:{_POOL_SECRET_A}", "k1")

    assert ju._admin_signing_key() == (_POOL_SECRET_A, "k1")
    token = ju.create_access_token("1", "admin", 1, role="admin")
    assert ju.verify_access_token(token)["kid"] == "k1"

    # 带 kid 的 token 只查轮换池：用 env 密钥签同 kid 的伪造 token 被拒
    now = int(time.time())
    forged = jose_jwt.encode({
        "sub": "1", "username": "admin", "type": "access", "ver": 1,
        "role": "admin", "kid": "k1", "iat": now, "exp": now + 900,
    }, _ENV_ADMIN_SECRET, algorithm=ju.JWT_ALGORITHM)
    assert ju.verify_access_token(forged) is None


def test_admin_key_rotation_keeps_old_kid_then_revokes(monkeypatch):
    """轮换：旧 kid 保留在池内时旧 token 有效，移除旧 kid 后旧 token 失效。"""
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    _set_admin_config(monkeypatch, f"k1:{_POOL_SECRET_A}", "k1")
    old_access = ju.create_access_token("1", "admin", 1, role="admin")
    old_refresh = ju.create_refresh_token("1", "admin", 1, role="admin")
    assert ju.verify_access_token(old_access)["kid"] == "k1"

    _set_admin_config(monkeypatch,
                      f"k1:{_POOL_SECRET_A},k2:{_POOL_SECRET_B}", "k2")
    assert ju.verify_access_token(old_access)["kid"] == "k1"
    assert ju.verify_refresh_token(old_refresh)["kid"] == "k1"
    new_access = ju.create_access_token("1", "admin", 1, role="admin")
    new_refresh = ju.create_refresh_token("1", "admin", 1, role="admin")
    assert ju.verify_access_token(new_access)["kid"] == "k2"
    assert ju.verify_refresh_token(new_refresh)["kid"] == "k2"

    _set_admin_config(monkeypatch, f"k2:{_POOL_SECRET_B}", "k2")
    assert ju.verify_access_token(old_access) is None
    assert ju.verify_refresh_token(old_refresh) is None
    assert ju.verify_access_token(new_access)["kid"] == "k2"
    assert ju.verify_refresh_token(new_refresh)["kid"] == "k2"


def test_legacy_env_token_without_kid_still_verifies_during_migration(monkeypatch):
    """无 kid 旧 token 回退 env 密钥：迁移期即使已配轮换池也仍可验，撤 env 后失效。"""
    monkeypatch.setenv("ADMIN_JWT_SECRET", _ENV_ADMIN_SECRET)
    _set_admin_config(monkeypatch, f"k1:{_POOL_SECRET_A}", "k1")
    now = int(time.time())
    legacy_access = jose_jwt.encode({
        "sub": "1", "username": "admin", "type": "access", "ver": 1,
        "role": "admin", "iat": now, "exp": now + 900,
    }, _ENV_ADMIN_SECRET, algorithm=ju.JWT_ALGORITHM)
    legacy_refresh = jose_jwt.encode({
        "sub": "1", "username": "admin", "type": "refresh", "ver": 1,
        "role": "admin", "iat": now, "exp": now + 3600, "max_exp": now + 3600,
    }, _ENV_ADMIN_SECRET, algorithm=ju.JWT_ALGORITHM)

    assert ju.verify_access_token(legacy_access)["role"] == "admin"
    assert ju.verify_refresh_token(legacy_refresh)["role"] == "admin"

    # 无 kid 只认 env/开发密钥，不查轮换池：撤掉 env 后旧 token 失效
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    assert ju.verify_access_token(legacy_access) is None
    assert ju.verify_refresh_token(legacy_refresh) is None


@pytest.mark.parametrize("kid,signing_secret", [
    ("k-unknown", _POOL_SECRET_A),     # 未知 kid：即使签名值是池内某把 secret 也拒
    ("k-unknown", _ENV_ADMIN_SECRET),  # 未知 kid：不回退 env
    ("k1", _ENV_ADMIN_SECRET),         # 已知 kid 但用 env 密钥签 → 只查池，拒
    ("k1", "z" * 40),                  # 已知 kid 但密钥错误 → 拒
])
def test_admin_token_with_invalid_kid_rejected(monkeypatch, kid, signing_secret):
    monkeypatch.setenv("ADMIN_JWT_SECRET", _ENV_ADMIN_SECRET)
    _set_admin_config(monkeypatch, f"k1:{_POOL_SECRET_A}", "k1")
    now = int(time.time())
    access_payload = {"sub": "1", "username": "admin", "type": "access", "ver": 1,
                      "role": "admin", "kid": kid, "iat": now, "exp": now + 900}
    refresh_payload = {"sub": "1", "username": "admin", "type": "refresh", "ver": 1,
                       "role": "admin", "kid": kid, "iat": now, "exp": now + 3600,
                       "max_exp": now + 3600}
    assert ju.verify_access_token(
        jose_jwt.encode(access_payload, signing_secret,
                        algorithm=ju.JWT_ALGORITHM)) is None
    assert ju.verify_refresh_token(
        jose_jwt.encode(refresh_payload, signing_secret,
                        algorithm=ju.JWT_ALGORITHM)) is None


@pytest.mark.parametrize("pool,kid_current", [
    (f"k1:{_POOL_SECRET_A}", ""),
    (f"k1:{_POOL_SECRET_A}", "k-missing"),
    (f"k1:{'a' * 31}", "k1"),
    (f"k1:{'a' * 31},k2:{_POOL_SECRET_B}", "k2"),
    (f"k1:{_POOL_SECRET_A},k1:{_POOL_SECRET_B}", "k1"),
    ("k1-" + "a" * 40, "k1"),
])
def test_admin_signing_key_rejects_invalid_config_pool(monkeypatch, pool, kid_current):
    """轮换池配置错误必须报错，不得静默回退 env。"""
    monkeypatch.setenv("ADMIN_JWT_SECRET", _ENV_ADMIN_SECRET)
    _set_admin_config(monkeypatch, pool, kid_current)
    with pytest.raises(RuntimeError):
        ju.create_access_token("1", "admin", 1, role="admin")
    with pytest.raises(RuntimeError):
        ju._admin_signing_secret()


def test_legacy_no_kid_token_rejected_in_production_without_env(monkeypatch):
    """生产判据下无 env：无 kid 旧 token 不得回退开发域分离哈希。"""
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    _set_admin_config(monkeypatch, f"k1:{_POOL_SECRET_A}", "k1")
    dev_secret = hashlib.sha256(
        b"grape-admin-jwt:" + ju._get_signing_secret()[0].encode("utf-8")).hexdigest()
    now = int(time.time())
    legacy = jose_jwt.encode({
        "sub": "1", "username": "admin", "type": "access", "ver": 1,
        "role": "admin", "iat": now, "exp": now + 900,
    }, dev_secret, algorithm=ju.JWT_ALGORITHM)

    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    assert ju.verify_access_token(legacy) is None

    # 模拟开发/测试（无生产判据）：同一 token 回退开发域分离哈希仍可验
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "dev_envelope_forbidden_reasons", lambda: [])
    assert ju.verify_access_token(legacy)["role"] == "admin", "开发/测试仍兼容开发密钥旧 token"


# ── 管理端密钥解析/校验缓存 ────────────────────────────────────────────────

def _count_admin_pool_work(monkeypatch):
    """包装 parser/校验函数并计数：缓存命中时这些函数不会被调用。"""
    real_parse = ju.parse_secret_pool
    real_validate_pool = ju._admin_validate_signing_pool
    real_validate_env = ju._admin_validate_env_key
    counts = {"parse": [], "validate": [], "env": []}

    def _parse(raw, label):
        counts["parse"].append(raw)
        return real_parse(raw, label)

    def _validate_pool(entries, kid_current):
        counts["validate"].append(kid_current)
        return real_validate_pool(entries, kid_current)

    def _validate_env(env_secret):
        counts["env"].append(env_secret)
        return real_validate_env(env_secret)

    monkeypatch.setattr(ju, "parse_secret_pool", _parse)
    monkeypatch.setattr(ju, "_admin_validate_signing_pool", _validate_pool)
    monkeypatch.setattr(ju, "_admin_validate_env_key", _validate_env)
    ju._clear_admin_key_caches()
    return counts


def test_admin_pool_parse_and_validation_cached(monkeypatch):
    """两次签发只解析/校验一次；验签/读池/兼容包装走缓存；配置变化自动失效。"""
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    counts = _count_admin_pool_work(monkeypatch)
    _set_admin_config(monkeypatch, f"k1:{_POOL_SECRET_A}", "k1")

    t1 = ju.create_access_token("1", "admin", 1, role="admin")
    t2 = ju.create_access_token("2", "admin", 1, role="admin")
    assert counts["parse"] == [f"k1:{_POOL_SECRET_A}"]
    assert counts["validate"] == ["k1"], "池校验只在缓存未命中时执行一次"

    # 验签、兼容包装、读池均命中缓存：不重复解析、不重复全量校验
    assert ju.verify_access_token(t1)["kid"] == "k1"
    assert ju.verify_access_token(t2)["kid"] == "k1"
    assert ju._admin_signing_secret() == _POOL_SECRET_A
    pool, err = ju._admin_secret_pool()
    assert err == "" and pool == {"k1": _POOL_SECRET_A}
    assert len(counts["parse"]) == 1 and len(counts["validate"]) == 1

    # 未知 kid 仍拒绝，且不触发重新解析/校验
    now = int(time.time())
    unknown = jose_jwt.encode({
        "sub": "1", "username": "admin", "type": "access", "ver": 1,
        "role": "admin", "kid": "k-unknown", "iat": now, "exp": now + 900,
    }, _POOL_SECRET_A, algorithm=ju.JWT_ALGORITHM)
    assert ju.verify_access_token(unknown) is None
    assert len(counts["parse"]) == 1 and len(counts["validate"]) == 1

    # 返回的 dict 是副本：调用方修改不污染缓存
    pool.clear()
    pool["k1"] = "tampered"
    pool2, err2 = ju._admin_secret_pool()
    assert err2 == "" and pool2 == {"k1": _POOL_SECRET_A}
    assert ju.verify_access_token(t1)["kid"] == "k1"

    # 配置变化（池 + kid_current）→ 重新解析与校验；旧 kid 在池内仍可验
    _set_admin_config(monkeypatch,
                      f"k1:{_POOL_SECRET_A},k2:{_POOL_SECRET_B}", "k2")
    t3 = ju.create_access_token("3", "admin", 1, role="admin")
    assert counts["parse"] == [f"k1:{_POOL_SECRET_A}",
                               f"k1:{_POOL_SECRET_A},k2:{_POOL_SECRET_B}"]
    assert counts["validate"] == ["k1", "k2"]
    assert ju.verify_access_token(t3)["kid"] == "k2"
    assert ju.verify_access_token(t1)["kid"] == "k1"
    assert len(counts["parse"]) == 2 and len(counts["validate"]) == 2

    # 仅 kid_current 变化 → 复用池解析缓存（不再 parse），但签发校验按新 key 重算
    _set_admin_config(monkeypatch,
                      f"k1:{_POOL_SECRET_A},k2:{_POOL_SECRET_B}", "k1")
    t4 = ju.create_access_token("4", "admin", 1, role="admin")
    assert ju.verify_access_token(t4)["kid"] == "k1"
    assert len(counts["parse"]) == 2 and len(counts["validate"]) == 3
    assert counts["validate"] == ["k1", "k2", "k1"]


def test_admin_env_and_dev_fallback_cache_invalidation(monkeypatch):
    """env 回退按 env 原值缓存并随 env 变化失效；开发回退不缓存。"""
    from src.kernel import security_config as sc
    counts = _count_admin_pool_work(monkeypatch)
    _set_admin_config(monkeypatch, "", "")
    monkeypatch.setattr(sc, "dev_envelope_forbidden_reasons", lambda: [])

    monkeypatch.setenv("ADMIN_JWT_SECRET", _ENV_ADMIN_SECRET)
    e1 = ju.create_access_token("1", "admin", 1, role="admin")
    e2 = ju.create_access_token("2", "admin", 1, role="admin")
    assert counts["env"] == [_ENV_ADMIN_SECRET], "同 env 两次签发只校验一次"
    assert ju.verify_access_token(e1)["role"] == "admin"
    assert counts["env"] == [_ENV_ADMIN_SECRET], "验签同样命中 env 缓存"

    new_env = "f" * 40
    monkeypatch.setenv("ADMIN_JWT_SECRET", new_env)
    e3 = ju.create_access_token("3", "admin", 1, role="admin")
    assert counts["env"] == [_ENV_ADMIN_SECRET, new_env], "env 变化自动换 key 重算"
    assert ju.verify_access_token(e3)["role"] == "admin"
    assert ju.verify_access_token(e1) is None, "旧 env 签的 token 在新 env 下失效"
    assert len(counts["env"]) == 2

    monkeypatch.setenv("ADMIN_JWT_SECRET", "short")
    with pytest.raises(RuntimeError):
        ju.create_access_token("4", "admin", 1, role="admin")
    assert counts["env"][-1] == "short", "短 env 的校验结果同样缓存"

    # 开发回退不缓存：无池无 env 时每次现算域分离哈希
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    dev_calls = []
    real_dev = ju._admin_dev_secret
    monkeypatch.setattr(ju, "_admin_dev_secret",
                        lambda: (dev_calls.append(1), real_dev())[1])
    ju.create_access_token("5", "admin", 1, role="admin")
    ju.create_access_token("6", "admin", 1, role="admin")
    assert len(dev_calls) == 2
    assert counts["parse"] == [] and counts["validate"] == []


def test_invalid_admin_pool_result_is_cached(monkeypatch):
    """非法池的解析/校验失败结果也缓存，重复调用不重复 parse/校验。"""
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    counts = _count_admin_pool_work(monkeypatch)
    _set_admin_config(monkeypatch, f"k1:{'a' * 31}", "k1")

    for _ in range(2):
        with pytest.raises(RuntimeError):
            ju.create_access_token("1", "admin", 1, role="admin")
    assert len(counts["parse"]) == 1 and len(counts["validate"]) == 1

    # 解析失败同样缓存（不再进入池校验）
    _set_admin_config(monkeypatch,
                      f"k1:{_POOL_SECRET_A},k1:{_POOL_SECRET_B}", "k1")
    for _ in range(2):
        with pytest.raises(RuntimeError):
            ju.create_access_token("2", "admin", 1, role="admin")
    assert len(counts["parse"]) == 2 and len(counts["validate"]) == 1


# ── 运行时/热加载材料独立性（C-03/R-02）──────────────────────────────────

def test_admin_runtime_hot_reload_rejects_pool_reusing_jwt_secret(monkeypatch):
    """热改池为 a1:<JWT_SECRET>：签发抛错，旧/伪造 admin token 均拒绝验签。"""
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    _set_admin_config(monkeypatch, f"k1:{_POOL_SECRET_A}", "k1")
    old = ju.create_access_token("1", "admin", 1, role="admin")
    assert ju.verify_access_token(old)["kid"] == "k1"

    # 热改：JWT_SECRET 与 admin 池 secret 相同（同 kid 保留），旧 token 仍带该 kid
    monkeypatch.setenv("JWT_SECRET", _POOL_SECRET_A)
    _set_admin_config(monkeypatch, f"k1:{_POOL_SECRET_A}", "k1")
    with pytest.raises(RuntimeError) as ei:
        ju.create_access_token("1", "admin", 1, role="admin")
    assert "JWT_SECRET" in str(ei.value), str(ei.value)
    assert ju.verify_access_token(old) is None, "复用 JWT_SECRET 的旧 admin token 不得验签"

    now = int(time.time())
    forged = jose_jwt.encode({
        "sub": "1", "username": "admin", "type": "access", "ver": 1,
        "role": "admin", "kid": "k1", "iat": now, "exp": now + 900,
    }, _POOL_SECRET_A, algorithm=ju.JWT_ALGORITHM)
    assert ju.verify_access_token(forged) is None
    assert ju.verify_refresh_token(forged) is None


def test_admin_runtime_rejects_env_reusing_jwt_secret(monkeypatch):
    """env ADMIN_JWT_SECRET 复用 JWT_SECRET：签发抛错，无 kid 伪造 token 拒绝。"""
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    monkeypatch.setenv("JWT_SECRET", _POOL_SECRET_A)
    monkeypatch.setenv("ADMIN_JWT_SECRET", _POOL_SECRET_A)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    _set_admin_config(monkeypatch, "", "")

    with pytest.raises(RuntimeError) as ei:
        ju.create_access_token("1", "admin", 1, role="admin")
    assert "ADMIN_JWT_SECRET" in str(ei.value) and "JWT_SECRET" in str(ei.value)
    now = int(time.time())
    forged = jose_jwt.encode({
        "sub": "1", "username": "admin", "type": "access", "ver": 1,
        "role": "admin", "iat": now, "exp": now + 900,
    }, _POOL_SECRET_A, algorithm=ju.JWT_ALGORITHM)
    assert ju.verify_access_token(forged) is None


def test_admin_runtime_rejects_admin_pool_reusing_jwt_pool(monkeypatch):
    """admin 池 secret 复用 security.json jwt.secret_keys：签发/验签 fail-closed。"""
    from src.kernel import security_config as sc
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    monkeypatch.setenv("JWT_SECRET", "j" * 40)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setattr(sc, "_load", lambda: {
        "admin_jwt": {"secret_keys": f"a1:{_POOL_SECRET_A}", "kid_current": "a1"},
        "jwt": {"secret_keys": f"j1:{_POOL_SECRET_A}"},
    })

    with pytest.raises(RuntimeError) as ei:
        ju.create_access_token("1", "admin", 1, role="admin")
    assert "jwt.secret_keys" in str(ei.value), str(ei.value)
    now = int(time.time())
    forged = jose_jwt.encode({
        "sub": "1", "username": "admin", "type": "access", "ver": 1,
        "role": "admin", "kid": "a1", "iat": now, "exp": now + 900,
    }, _POOL_SECRET_A, algorithm=ju.JWT_ALGORITHM)
    assert ju.verify_access_token(forged) is None


def test_admin_runtime_material_validation_cached_and_invalidated(monkeypatch):
    """材料校验按原始值缓存：同输入只算一次；JWT_SECRET 变化使缓存失效并拒绝。"""
    from src.kernel import security_config as sc

    calls = []
    real = ju.secret_material_error

    def _wrapped(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(ju, "secret_material_error", _wrapped)
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    _set_admin_config(monkeypatch, f"k1:{_POOL_SECRET_A}", "k1")

    t1 = ju.create_access_token("1", "admin", 1, role="admin")
    t2 = ju.create_access_token("2", "admin", 1, role="admin")
    assert ju.verify_access_token(t1)["kid"] == "k1"
    assert ju.verify_access_token(t2)["kid"] == "k1"
    assert ju._admin_signing_secret() == _POOL_SECRET_A
    assert len(calls) == 1, "同原始输入下材料校验只应执行一次（缓存命中）"

    monkeypatch.setenv("JWT_SECRET", _POOL_SECRET_A)
    with pytest.raises(RuntimeError):
        ju.create_access_token("3", "admin", 1, role="admin")
    assert len(calls) == 2, "JWT_SECRET 变化必须使材料校验缓存失效并重算"


def test_admin_pool_runtime_rejects_jwt_secret_reuse(monkeypatch):
    """运行期签发路径与启动门禁同口径：admin_jwt 池复用 JWT_SECRET 必须拒绝。"""
    monkeypatch.setenv("JWT_SECRET", "j" * 64)
    _set_admin_config(monkeypatch, f"k1:{'j' * 64}", "k1")
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        ju.create_access_token("1", "admin", 1, role="admin")
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        ju._admin_signing_secret()


def test_admin_env_runtime_rejects_jwt_secret_reuse(monkeypatch):
    """env 回退路径：ADMIN_JWT_SECRET 与 JWT_SECRET 相同同样拒绝。"""
    monkeypatch.setenv("JWT_SECRET", "j" * 64)
    monkeypatch.setenv("ADMIN_JWT_SECRET", "j" * 64)
    _set_admin_config(monkeypatch, "", "")
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        ju.create_access_token("1", "admin", 1, role="admin")
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        ju._admin_signing_secret()


def test_admin_pool_runtime_rejects_jwt_pool_reuse_after_reload(monkeypatch):
    """jwt.secret_keys 热加载后与 admin 池撞值：admin 校验缓存失效并拒绝。"""
    from src.kernel import security_config as sc
    monkeypatch.delenv("JWT_SECRET", raising=False)
    secret = "x" * 40
    monkeypatch.setattr(sc, "_load", lambda: {
        "admin_jwt": {"secret_keys": f"a1:{secret}", "kid_current": "a1"},
    })
    token = ju.create_access_token("1", "admin", 1, role="admin")
    assert ju.verify_access_token(token)["role"] == "admin"

    monkeypatch.setattr(sc, "_load", lambda: {
        "admin_jwt": {"secret_keys": f"a1:{secret}", "kid_current": "a1"},
        "jwt": {"secret_keys": f"j1:{secret}", "kid_current": "j1"},
    })
    with pytest.raises(RuntimeError, match="jwt.secret_keys"):
        ju.create_access_token("2", "admin", 1, role="admin")
    assert ju.verify_access_token(token) is None, "复用 jwt 池材料的 old kid 验签必须拒绝"


def test_admin_verify_rejects_pool_reusing_jwt_secret(monkeypatch):
    """验签路径：kid 命中但池密钥复用 JWT_SECRET 时不得放行。"""
    monkeypatch.setenv("JWT_SECRET", "j" * 64)
    now = int(time.time())
    forged = jose_jwt.encode({
        "sub": "1", "username": "admin", "type": "access", "ver": 1,
        "role": "admin", "kid": "k1", "iat": now, "exp": now + 900,
    }, "j" * 64, algorithm=ju.JWT_ALGORITHM)
    _set_admin_config(monkeypatch, f"k1:{'j' * 64}", "k1")
    assert ju.verify_access_token(forged) is None


