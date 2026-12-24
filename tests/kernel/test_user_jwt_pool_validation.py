"""用户 JWT 池配置 fail-closed：kid_current/语法/材料校验、热加载与启动门禁。

覆盖：
- security.json jwt 池非空时：kid_current 必须命中池内、每个 secret ≥32、池语法合法；
  非法配置 → validate_jwt_secret() False、_get_signing_secret() 抛 RuntimeError（即使
  JWT_SECRET 很强也不回退）、user_pool_config_error() 给出明确原因；
- 只有 kid_current 无 secret_keys 同样报错；(secret_keys, kid_current) 均空保持
  JWT_SECRET / 开发随机回退与既有 monkeypatch 模块变量 hook；
- 非法配置仍保留已解析 _SECRET_KEYS 供旧 kid token 验签；
- 热加载 好→坏→好；
- main.py / grape_server.py 启动门禁（生产判据与 dev）输出明确池配置错误；
- 用例结束恢复 security_config / jwt_utils 全局状态。
"""
from __future__ import annotations

import importlib
import json
import os
import time

import pytest
from jose import jwt as jose_jwt

from src.kernel import security_config as sc
from src.kernel.auth_sdk import jwt_utils as ju

_POOL_A = "a" * 40
_POOL_B = "b" * 40
_ENV_JWT = "j" * 64


def _write_config(path, data=None, *, text=None):
    """写 security.json 并推进 mtime_ns，确保热加载能感知指纹变化。"""
    try:
        prev_ns = path.stat().st_mtime_ns
    except FileNotFoundError:
        prev_ns = 0
    path.write_text(text if text is not None else json.dumps(data), encoding="utf-8")
    st = path.stat()
    now_ns = max(time.time_ns(), st.st_mtime_ns, prev_ns) + 1_000_000
    os.utime(path, ns=(st.st_atime_ns, now_ns))
    return path


@pytest.fixture
def user_pool_config(monkeypatch, tmp_path):
    """临时 security.json + 隔离/恢复 security_config 与 jwt_utils 全局状态。"""
    for name in ("JWT_SECRET", "ADMIN_JWT_SECRET", "GRAPE_LLM_TOKEN_SECRET",
                 "JWT_ALLOW_LEGACY_NOKID",
                 "DEVOPS_DB_NAME", "DEVOPS_DB_URL", "GRAPE_DSN_RUNTIME",
                 "GRAPE_DSN_MGMT", "GRAPE_DSN_INSIGHT", "GRAPE_RUNTIME_DB_NAME",
                 "GRAPE_HOST_ENV", "RUNTIME_TASK_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)

    path = tmp_path / "security.json"
    monkeypatch.setattr(sc, "_SECURITY_CONFIG_PATH", str(path))
    monkeypatch.setattr(sc, "_RELOAD_CHECK_SECONDS", 0.0)
    for name, value in (("_config", None), ("_config_sig", None),
                        ("_loaded_config", None), ("_loaded_path", None),
                        ("_last_check", 0.0), ("_last_load_warn", 0.0),
                        ("_last_load_warn_key", "")):
        monkeypatch.setattr(sc, name, value)

    # 用户 JWT 池恢复为「无池」初态；monkeypatch 记录原值并在 teardown 恢复
    for name, value in (("_POOL_SNAPSHOT", ("", "")),
                        ("_SECRET_KEYS_RAW", ""),
                        ("JWT_KID_CURRENT", ""),
                        ("_SECRET_KEYS", {}),
                        ("_SIGNING_KID", ""),
                        ("_SIGNING_SECRET", ""),
                        ("_USER_POOL_ERROR", ""),
                        ("_DEV_EPHEMERAL_SECRET", ""),
                        ("_LEGACY_NOKID_FALLBACK_COUNT", 0),
                        ("JWT_SECRET", "")):
        monkeypatch.setattr(ju, name, value)

    sc._clear_pool_parse_caches()
    yield path
    sc._clear_pool_parse_caches()


def _strong_env(monkeypatch):
    """模拟强 JWT_SECRET env（模块变量 + env 同时设置，验证不会被池错误绕过）。"""
    monkeypatch.setenv("JWT_SECRET", _ENV_JWT)
    monkeypatch.setattr(ju, "JWT_SECRET", _ENV_JWT)


def _legacy_nokid_token(secret: str = _ENV_JWT, sub: str = "1") -> str:
    now = int(time.time())
    return jose_jwt.encode({
        "sub": sub, "username": "alice", "type": "access", "ver": 0,
        "iat": now, "exp": now + 600,
    }, secret, algorithm=ju.JWT_ALGORITHM)


# ── 池配置非法：fail-closed ────────────────────────────────────────────────

@pytest.mark.parametrize("cfg,expect", [
    ({"jwt": {"secret_keys": f"k1:{_POOL_A}", "kid_current": "k-typo"}},
     "jwt.kid_current 不在 jwt.secret_keys 中"),
    ({"jwt": {"secret_keys": f"k1:{_POOL_A}", "kid_current": ""}},
     "kid_current"),
    ({"jwt": {"secret_keys": "k1", "kid_current": "k1"}}, "jwt.secret_keys"),
    ({"jwt": {"secret_keys": f"k1:{'a' * 31}", "kid_current": "k1"}}, "过短"),
    ({"jwt": {"secret_keys": "", "kid_current": "k1"}}, "jwt.secret_keys"),
])
def test_invalid_pool_config_fails_closed(user_pool_config, monkeypatch, cfg, expect):
    """kid_current 拼错/缺失/池语法错/短 secret/只有 kid_current：fail-closed 不回退 env。"""
    _strong_env(monkeypatch)
    _write_config(user_pool_config, cfg)

    assert ju.validate_jwt_secret() is False, "池配置错误时即使 JWT_SECRET 强也必须拒绝"
    err = ju.user_pool_config_error()
    assert err and expect in err, err

    with pytest.raises(RuntimeError) as ei:
        ju._get_signing_secret()
    assert expect in str(ei.value), str(ei.value)
    with pytest.raises(RuntimeError):
        ju.create_access_token("1", "alice", 1)
    assert ju._DEV_EPHEMERAL_SECRET == "", "不得回退进程内随机兜底密钥"


def test_short_other_key_invalidates_signing_but_keeps_old_kid_verify(
        user_pool_config, monkeypatch):
    """池内任一 secret 过短都判配置错误；已解析的旧 kid 仍用于验签。"""
    _strong_env(monkeypatch)
    _write_config(user_pool_config, {"jwt": {"secret_keys": f"k1:{_POOL_A}", "kid_current": "k1"}})
    old_token = ju.create_access_token("1", "alice", 1)
    refresh_token = ju.create_refresh_token("1", "alice", 1)

    _write_config(user_pool_config, {"jwt": {
        "secret_keys": f"k1:{_POOL_A},k2:{'b' * 31}", "kid_current": "k1"}})
    assert ju.validate_jwt_secret() is False
    assert "过短" in ju.user_pool_config_error()
    with pytest.raises(RuntimeError):
        ju._get_signing_secret()
    assert ju._SECRET_KEYS == {"k1": _POOL_A, "k2": "b" * 31}
    assert ju._SIGNING_KID == "" and ju._SIGNING_SECRET == ""
    assert ju.verify_access_token(old_token)["kid"] == "k1"
    assert ju.verify_refresh_token(refresh_token)["kid"] == "k1"
    # 短于 32 字符的池 secret 即使 kid 命中也不得验签（伪造 token 拒绝）
    assert ju._get_verify_secret("k2") is None
    now = int(time.time())
    forged = jose_jwt.encode({
        "sub": "1", "username": "alice", "type": "access", "ver": 0,
        "kid": "k2", "iat": now, "exp": now + 600,
    }, "b" * 31, algorithm=ju.JWT_ALGORITHM)
    assert ju.verify_access_token(forged) is None


def test_old_kid_tokens_still_verify_when_kid_current_broken(
        user_pool_config, monkeypatch):
    """kid_current 拼错时签发 fail-closed，但池内已解析旧 kid 仍可验旧 token/refresh。"""
    _strong_env(monkeypatch)
    _write_config(user_pool_config, {"jwt": {"secret_keys": f"k1:{_POOL_A}", "kid_current": "k1"}})
    old_access = ju.create_access_token("1", "alice", 1)
    old_refresh = ju.create_refresh_token("1", "alice", 1)
    assert ju.verify_access_token(old_access)["kid"] == "k1"

    _write_config(user_pool_config, {"jwt": {
        "secret_keys": f"k1:{_POOL_A}", "kid_current": "k-typo"}})
    assert ju.validate_jwt_secret() is False
    assert "jwt.kid_current" in ju.user_pool_config_error()
    with pytest.raises(RuntimeError):
        ju._get_signing_secret()
    assert ju._SECRET_KEYS == {"k1": _POOL_A}
    assert ju._SIGNING_KID == "" and ju._SIGNING_SECRET == ""
    assert ju._get_verify_secret("k1") == _POOL_A
    assert ju.verify_access_token(old_access)["kid"] == "k1"
    assert ju.verify_refresh_token(old_refresh)["kid"] == "k1"
    assert ju._get_verify_secret("k-unknown") is None


# ── 无池回退与 monkeypatch hook 兼容 ──────────────────────────────────────

def test_no_pool_strong_env_fallback(user_pool_config, monkeypatch):
    """(secret_keys, kid_current) 均空：强 JWT_SECRET 回退保持原行为。"""
    _strong_env(monkeypatch)
    assert ju.validate_jwt_secret() is True
    assert ju.user_pool_config_error() == ""
    assert ju._get_signing_secret() == (_ENV_JWT, "")
    assert ju._get_verify_secret("") == _ENV_JWT

    _write_config(user_pool_config, {"jwt": {"secret_keys": "", "kid_current": ""}})
    assert ju.validate_jwt_secret() is True
    assert ju.user_pool_config_error() == ""
    assert ju._get_signing_secret() == (_ENV_JWT, "")


def test_no_pool_dev_random_fallback(user_pool_config):
    """无池无 JWT_SECRET：开发/测试进程内随机兜底保持可用。"""
    assert ju.validate_jwt_secret() is True
    assert ju.user_pool_config_error() == ""
    secret, kid = ju._get_signing_secret()
    assert len(secret) >= 32 and kid == ""
    assert ju._get_signing_secret() == (secret, kid)


@pytest.mark.parametrize("cfg,env", [
    ({"env": "production"}, {}),
    ({"env": "development"}, {"DEVOPS_DB_NAME": "sample_prod_db"}),
    ({"env": "development"}, {"GRAPE_HOST_ENV": "production"}),
])
def test_production_criteria_without_pool_fails_closed(
        user_pool_config, monkeypatch, cfg, env):
    """生产判据（env=production / prod DSN / prod 主机）无池：强 JWT_SECRET 也不放行。"""
    _strong_env(monkeypatch)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    _write_config(user_pool_config, cfg)

    assert ju.validate_jwt_secret() is False, "生产判据无池时即使 JWT_SECRET 强也必须拒绝"
    assert ju.user_pool_config_error() == "", "无配置池不是池语法/材料配置错误"
    with pytest.raises(RuntimeError) as ei:
        ju._get_signing_secret()
    assert "生产判据" in str(ei.value) and "jwt.secret_keys" in str(ei.value)
    with pytest.raises(RuntimeError):
        ju.create_access_token("1", "alice", 1)

    now = int(time.time())
    forged_kid = jose_jwt.encode({
        "sub": "1", "username": "alice", "type": "access", "ver": 0,
        "kid": "k1", "iat": now, "exp": now + 600,
    }, _ENV_JWT, algorithm=ju.JWT_ALGORITHM)
    assert ju.verify_access_token(forged_kid) is None, "无池时 kid token 无验签密钥"
    # 无 kid 旧 token 的 env 回退保留（迁移兼容）；但生产判据下不能借此签发新 token
    legacy = jose_jwt.encode({
        "sub": "1", "username": "alice", "type": "access", "ver": 0,
        "iat": now, "exp": now + 600,
    }, _ENV_JWT, algorithm=ju.JWT_ALGORITHM)
    assert (ju.verify_access_token(legacy) or {}).get("sub") == "1"


def test_production_criteria_no_pool_no_env_no_ephemeral_verify(
        user_pool_config, monkeypatch):
    """生产判据无池无强 env：无 kid 验签也不得回退开发随机密钥。"""
    _write_config(user_pool_config, {"env": "production"})
    assert ju.validate_jwt_secret() is False
    assert ju.user_pool_config_error() == ""
    assert ju._get_verify_secret("") is None
    assert ju._DEV_EPHEMERAL_SECRET == ""


@pytest.mark.parametrize("cfg,env", [
    ({"env": "production"}, {}),
    ({"env": "development"}, {"DEVOPS_DB_NAME": "sample_prod_db"}),
    ({"env": "development"}, {"GRAPE_HOST_ENV": "production"}),
])
def test_production_pool_rejects_legacy_nokid_by_default(
        user_pool_config, monkeypatch, cfg, env):
    """生产判据 + 有效 jwt 池 + 开关关闭：无 kid 伪造 token 拒绝，带 kid 正常 token 放行。"""
    _strong_env(monkeypatch)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    cfg_data = dict(cfg)
    cfg_data["jwt"] = {"secret_keys": f"k1:{_POOL_A}", "kid_current": "k1"}
    _write_config(user_pool_config, cfg_data)

    forged = _legacy_nokid_token()
    assert ju._get_verify_secret("") is None
    assert ju.verify_access_token(forged) is None
    assert ju.verify_refresh_token(jose_jwt.encode({
        "sub": "1", "username": "alice", "type": "refresh", "ver": 0,
        "max_exp": int(time.time()) + 3600,
        "iat": int(time.time()), "exp": int(time.time()) + 600,
    }, _ENV_JWT, algorithm=ju.JWT_ALGORITHM)) is None

    normal = ju.create_access_token("1", "alice", 1)
    payload = ju.verify_access_token(normal)
    assert payload and payload["kid"] == "k1" and payload["sub"] == "1"
    assert ju._LEGACY_NOKID_FALLBACK_COUNT == 0


@pytest.mark.parametrize("bad_cfg", [
    {"secret_keys": f"k1:{_POOL_A}", "kid_current": "k2"},
    {"secret_keys": f"k1:{'a' * 10}", "kid_current": "k1"},
])
def test_production_hot_reload_bad_pool_still_rejects_legacy_nokid(
        user_pool_config, monkeypatch, bad_cfg):
    """生产判据 + 池热加载由好变坏：无 kid 回退仍默认拒绝。"""
    _strong_env(monkeypatch)
    _write_config(user_pool_config, {"env": "production", "jwt": {
        "secret_keys": f"k1:{_POOL_A}", "kid_current": "k1"}})
    forged = _legacy_nokid_token()
    assert ju.verify_access_token(forged) is None

    _write_config(user_pool_config, {"env": "production", "jwt": bad_cfg})
    assert ju.user_pool_config_error() != ""
    assert ju._get_verify_secret("") is None
    assert ju.verify_access_token(forged) is None
    assert ju._LEGACY_NOKID_FALLBACK_COUNT == 0


def test_legacy_nokid_switch_warns_and_counts(user_pool_config, monkeypatch, caplog):
    """兼容开关开启：生产判据+池下允许无 kid 回退 JWT_SECRET，WARNING 并计数。"""
    _strong_env(monkeypatch)
    monkeypatch.setenv("JWT_ALLOW_LEGACY_NOKID", "1")
    _write_config(user_pool_config, {"env": "production", "jwt": {
        "secret_keys": f"k1:{_POOL_A}", "kid_current": "k1"}})

    forged = _legacy_nokid_token(sub="42")
    with caplog.at_level("WARNING", logger="devops-bot"):
        assert ju.verify_access_token(forged)["sub"] == "42"
    assert ju._LEGACY_NOKID_FALLBACK_COUNT == 1
    assert any("JWT_ALLOW_LEGACY_NOKID" in r.message for r in caplog.records)

    with caplog.at_level("WARNING", logger="devops-bot"):
        assert ju.verify_access_token(forged)["sub"] == "42"
    assert ju._LEGACY_NOKID_FALLBACK_COUNT == 2


def test_non_production_pool_keeps_legacy_nokid_fallback(user_pool_config, monkeypatch):
    """非生产 + 池：保持原逻辑，无 kid 旧 token 仍按 JWT_SECRET 验签且不告警计数。"""
    _strong_env(monkeypatch)
    _write_config(user_pool_config, {
        "env": "development",
        "jwt": {"secret_keys": f"k1:{_POOL_A}", "kid_current": "k1"},
    })
    legacy = _legacy_nokid_token()
    assert ju.verify_access_token(legacy)["sub"] == "1"
    assert ju._LEGACY_NOKID_FALLBACK_COUNT == 0


def test_module_hook_compat_without_pool(user_pool_config, monkeypatch):
    """只 monkeypatch 模块级 _SECRET_KEYS/_SIGNING_* 的既有测试不被覆盖/阻断。"""
    monkeypatch.setattr(ju, "_SIGNING_SECRET", "s" * 40, raising=False)
    monkeypatch.setattr(ju, "_SIGNING_KID", "k1", raising=False)
    monkeypatch.setattr(ju, "_SECRET_KEYS", {"k1": "s" * 40}, raising=False)

    assert ju.user_pool_config_error() == ""
    assert ju.validate_jwt_secret() is True
    assert ju._get_signing_secret() == ("s" * 40, "k1")
    assert ju._get_verify_secret("k1") == "s" * 40


# ── 热加载 好 → 坏 → 好 ───────────────────────────────────────────────────

def test_hot_reload_good_bad_good(user_pool_config, monkeypatch):
    """配置从合法到非法再到合法：错误状态随快照刷新，旧 kid 验签保持。"""
    _strong_env(monkeypatch)
    good = {"jwt": {"secret_keys": f"k1:{_POOL_A}", "kid_current": "k1"}}
    _write_config(user_pool_config, good)
    t_old = ju.create_access_token("1", "alice", 1)
    assert ju.validate_jwt_secret() is True
    assert ju.user_pool_config_error() == ""
    assert ju.verify_access_token(t_old)["kid"] == "k1"

    _write_config(user_pool_config, {"jwt": {
        "secret_keys": f"k1:{_POOL_A}", "kid_current": "k-bad"}})
    assert ju.validate_jwt_secret() is False
    assert "jwt.kid_current 不在 jwt.secret_keys 中" in ju.user_pool_config_error()
    with pytest.raises(RuntimeError):
        ju._get_signing_secret()
    assert ju.verify_access_token(t_old)["kid"] == "k1", "坏配置下旧 kid 仍可验"

    _write_config(user_pool_config, {"jwt": {
        "secret_keys": f"k1:{_POOL_A},k2:{_POOL_B}", "kid_current": "k2"}})
    assert ju.validate_jwt_secret() is True
    assert ju.user_pool_config_error() == ""
    t_new = ju.create_access_token("2", "alice", 1)
    assert ju.verify_access_token(t_new)["kid"] == "k2"
    assert ju.verify_access_token(t_old)["kid"] == "k1"


# ── 启动门禁（main.py / grape_server.py）──────────────────────────────────

@pytest.mark.parametrize("module_name", ["src.api.main", "src.api.grape_server"])
@pytest.mark.parametrize("production", [True, False])
def test_startup_gate_reports_user_pool_error(user_pool_config, monkeypatch,
                                              module_name, production):
    """启动门禁优先输出明确池错误；生产与 dev 下非法池配置都阻止启动。"""
    from src.domains.mgmt.auth import providers as prov
    from src.api import db_setup as dbs

    # 先按干净环境导入入口模块，避免模块级初始化吃到本用例的强密钥/坏配置
    mod = importlib.import_module(module_name)
    monkeypatch.setattr(prov, "list_providers", lambda: [])
    monkeypatch.setattr(prov, "get_provider", lambda _p: {})
    monkeypatch.setattr(dbs, "append_default_admin_password_error", lambda _errors: None)
    _strong_env(monkeypatch)
    if production:
        monkeypatch.setattr(sc, "is_production", lambda: True)
    _write_config(user_pool_config, {"jwt": {
        "secret_keys": f"k1:{_POOL_A}", "kid_current": "k-typo"}})

    with pytest.raises(SystemExit) as ei:
        mod._startup_security_check()
    msg = str(ei.value)
    assert "JWT 密钥池配置错误" in msg, msg
    assert "jwt.kid_current 不在 jwt.secret_keys 中" in msg, msg


@pytest.mark.parametrize("module_name", ["src.api.main", "src.api.grape_server"])
@pytest.mark.parametrize("cfg,env", [
    ({"env": "production"}, {}),
    ({"env": "development"}, {"DEVOPS_DB_NAME": "sample_prod_db"}),
    ({"env": "development"}, {"GRAPE_HOST_ENV": "production"}),
    (None, {"DEVOPS_DB_NAME": "sample_prod_db"}),
])
def test_startup_gate_requires_user_pool_under_production_criteria(
        user_pool_config, monkeypatch, module_name, cfg, env):
    """R-04：env=production 以及 DB/主机生产判据下，无池都报明确池配置错误并拒绝启动。"""
    from src.domains.mgmt.auth import providers as prov
    from src.api import db_setup as dbs

    mod = importlib.import_module(module_name)
    monkeypatch.setattr(prov, "list_providers", lambda: [])
    monkeypatch.setattr(prov, "get_provider", lambda _p: {})
    monkeypatch.setattr(dbs, "append_default_admin_password_error", lambda _errors: None)
    _strong_env(monkeypatch)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    if cfg is not None:
        _write_config(user_pool_config, cfg)

    with pytest.raises(SystemExit) as ei:
        mod._startup_security_check()
    msg = str(ei.value)
    assert "生产判据" in msg, msg
    assert "jwt.secret_keys" in msg and "jwt.kid_current" in msg, msg
    assert "不得回退 JWT_SECRET 或开发随机密钥" in msg, msg
