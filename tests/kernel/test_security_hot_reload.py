"""security.json 热加载 + 用户 JWT / 管理端 / LLM broker 密钥池动态轮换。

覆盖：
- security.json 创建/修改/删除自动加载（TTL 轮询，不重启）；reload()/reload_if_changed()
  语义与读取失败不缓存；
- jwt_utils 用户 JWT 池按 (get_jwt_secret_keys(), get_jwt_kid_current()) 快照热刷新，
  同时保留模块级变量作为 monkeypatch hook；
- 三域轮换：保留旧 kid 时旧 token/旧 admin token/旧 broker 票仍可验，移除旧 kid 后失效；
- 池解析缓存随配置重载清空；
- 用例结束恢复 security_config / jwt_utils 全局状态与临时文件。
"""
from __future__ import annotations

import json
import os
import time

import pytest

from src.kernel import security_config as sc
from src.kernel.auth_sdk import jwt_utils as ju

_SECRET_A = "a" * 40
_SECRET_B = "b" * 40
_ADMIN_A = "m" * 40
_ADMIN_B = "n" * 40
_BROKER_A = "p" * 40
_BROKER_B = "q" * 40
_JWT_ENV_SECRET = "j" * 64


def _write_config(path, data=None, *, text=None):
    """写 security.json 并推进 mtime_ns，确保文件指纹变化可被热加载感知。"""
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
def hot_config(monkeypatch, tmp_path):
    """把 security.json 指向临时文件，并隔离/恢复 security_config 与 jwt_utils 状态。"""
    from src.domains.runtime.agents.sandbox import token as broker_token

    for name in ("JWT_SECRET", "ADMIN_JWT_SECRET", "GRAPE_LLM_TOKEN_SECRET",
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

    # 用户 JWT 池恢复为「空配置」快照；monkeypatch 记录原始模块变量并在 teardown 恢复
    for name, value in (("_POOL_SNAPSHOT", ("", "")),
                        ("_SECRET_KEYS_RAW", ""),
                        ("JWT_KID_CURRENT", ""),
                        ("_SECRET_KEYS", {}),
                        ("_SIGNING_KID", ""),
                        ("_SIGNING_SECRET", ""),
                        ("_USER_POOL_ERROR", ""),
                        ("_DEV_EPHEMERAL_SECRET", "")):
        monkeypatch.setattr(ju, name, value)

    sc._clear_pool_parse_caches()
    ju._clear_admin_key_caches()
    broker_token.reset_material_cache()
    yield path
    sc._clear_pool_parse_caches()
    ju._clear_admin_key_caches()
    broker_token.reset_material_cache()


# ── security.json 热加载 ──────────────────────────────────────────────────

def test_config_create_modify_delete_autoload(hot_config):
    """文件创建/修改自动生效；删除时保留 last-known-good，恢复后重新加载。"""
    path = hot_config
    assert sc.get_security_config_path() == str(path)
    assert sc._load() == {}
    assert sc.is_production() is False

    _write_config(path, {"env": "production", "credential_kdf_salt": "salt-v1"})
    assert sc._load()["env"] == "production"
    assert sc.is_production() is True

    _write_config(path, {"env": "development", "credential_kdf_salt": "salt-v2"})
    assert sc._load()["env"] == "development"
    assert sc.is_production() is False

    path.unlink()
    assert sc._load()["env"] == "development", "删除文件保留 last-known-good，不清空"
    assert sc.is_production() is False

    _write_config(path, {"env": "production"})
    assert sc.is_production() is True
    assert sc._load()["env"] == "production"


def test_load_auto_reloads_after_ttl_elapsed(hot_config, monkeypatch):
    """TTL 过期后 _load 自行感知文件变化并重载（不依赖 reload_if_changed）。"""
    path = hot_config
    monkeypatch.setattr(sc, "_RELOAD_CHECK_SECONDS", 0.01)

    _write_config(path, {"env": "production"})
    assert sc._load()["env"] == "production"

    _write_config(path, {"env": "development"})
    time.sleep(0.03)
    assert sc._load()["env"] == "development"


def test_reload_ttl_and_reload_if_changed_semantics(hot_config, monkeypatch):
    """TTL 内 _load 用缓存；reload_if_changed 忽略 TTL 立即检查；reload 强制重读。"""
    path = hot_config
    monkeypatch.setattr(sc, "_RELOAD_CHECK_SECONDS", 3600.0)

    assert sc._load() == {}
    _write_config(path, {"env": "production"})
    assert sc._load() == {}, "TTL 内不重读文件；创建文件由 reload_if_changed 立即感知"
    assert sc.reload_if_changed() is True
    assert sc.get_env() == "production"
    assert sc.reload_if_changed() is False

    _write_config(path, {"env": "development"})
    assert sc._load()["env"] == "production", "TTL 内返回缓存"
    assert sc.reload_if_changed() is True
    assert sc._load()["env"] == "development"

    _write_config(path, {"env": "production"})
    assert sc.reload() == {"env": "production"}, "reload() 忽略 TTL 强制重读"
    assert sc.reload_if_changed() is False

    path.unlink()
    assert sc._load()["env"] == "production", "TTL 内删除由 reload_if_changed 立即感知"
    assert sc.reload_if_changed() is True
    assert sc._load()["env"] == "production", "删除失败保留 last-known-good 旧配置"
    assert sc.is_production() is True, "配置失效期间生产判据不退化"

    _write_config(path, {"env": "development"})
    assert sc.reload_if_changed() is True
    assert sc._load()["env"] == "development", "文件恢复后强制重读成功才替换"
    assert sc.reload_if_changed() is False


def test_malformed_config_keeps_last_known_good_and_recovers(hot_config, monkeypatch):
    """坏 JSON 保留 last-known-good 并告警；修好后自动恢复（首次无配置仍按 dev）。"""
    path = hot_config
    warnings = []
    monkeypatch.setattr(sc.log, "warning", lambda msg, *a, **k: warnings.append(msg % a if a else msg))

    _write_config(path, {"env": "production"})
    assert sc.is_production() is True

    _write_config(path, text="{not-json")
    assert sc.reload_if_changed() is True
    assert sc._load()["env"] == "production", "坏 JSON 不得清空已生效的生产配置"
    assert sc.is_production() is True
    assert any("last-known-good" in w for w in warnings), warnings

    assert sc.reload()["env"] == "production", "reload() 失败同样保留旧配置"
    assert sc.is_production() is True

    _write_config(path, {"env": "development"})
    assert sc._load()["env"] == "development", "文件修好后自动恢复"
    assert sc.is_production() is False

    # 首次加载就坏 JSON（无 last-known-good）：按开发空配置处理且不抛异常/不缓存失败
    for name, value in (("_config", None), ("_loaded_config", None),
                        ("_config_sig", None), ("_loaded_path", None),
                        ("_last_check", 0.0), ("_last_load_warn", 0.0),
                        ("_last_load_warn_key", "")):
        monkeypatch.setattr(sc, name, value)
    path.unlink()
    _write_config(path, text="{not-json")
    assert sc._load() == {}
    assert sc.is_production() is False
    _write_config(path, {"env": "production"})
    assert sc._load() == {"env": "production"}


def test_delete_and_read_failure_keep_last_known_good(hot_config, monkeypatch):
    """文件删除 / 读取失败 / stat 失败均保留 last-known-good，生产判据不退化。"""
    path = hot_config
    _write_config(path, {"env": "production", "credential_keys": "ck1:test"})
    assert sc._load()["env"] == "production"

    # 删除：保留旧配置与生产判据
    path.unlink()
    assert sc._load()["env"] == "production"
    assert sc.is_production() is True
    assert sc.get_credential_keys().startswith("ck1:")

    # 恢复文件后，读取失败（权限/IO 错误）同样保留旧配置
    _write_config(path, {"env": "development"})
    real_open = sc.open if hasattr(sc, "open") else open
    monkeypatch.setattr(sc, "open", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")), raising=False)
    assert sc.reload_if_changed() is True
    assert sc._load()["env"] == "production", "读取失败不得降级到 dev"
    assert sc.is_production() is True
    monkeypatch.setattr(sc, "open", real_open, raising=False)
    assert sc._load()["env"] == "development"

    # stat 失败（非 missing）：保留 last-known-good
    _write_config(path, {"env": "production"})
    assert sc._load()["env"] == "production"
    monkeypatch.setattr(sc, "_file_signature", lambda _p: None)
    assert sc._load()["env"] == "production"
    assert sc.is_production() is True


def test_config_field_type_errors_safe_and_retain_last_known_good(hot_config, monkeypatch):
    """顶层/字段类型错误不裸 AttributeError；有 LKG 时保留旧配置，无 LKG 时按 dev 空配置。"""
    path = hot_config
    warnings = []
    monkeypatch.setattr(sc.log, "warning", lambda msg, *a, **k: warnings.append(msg % a if a else msg))

    # 无 LKG：坏类型按读取失败处理（dev 空配置），getter 不抛 AttributeError
    _write_config(path, {"env": 123, "jwt": "bad", "credential_keys": 42})
    assert sc._load() == {}
    assert sc.is_production() is False
    assert sc.get_jwt_secret_keys() == "" and sc.get_jwt_kid_current() == ""
    assert sc.get_credential_keys()  # 仍可走 env/dev 回退，不抛异常

    # 有 LKG：坏类型保留旧配置
    _write_config(path, {"env": "production", "jwt": {"secret_keys": "k1:" + "a" * 40, "kid_current": "k1"}})
    assert sc._load()["env"] == "production"
    _write_config(path, text="[]")
    assert sc._load()["env"] == "production", "顶层非 dict 视为读取失败，保留 LKG"
    assert sc.is_production() is True
    _write_config(path, {"env": 123})
    assert sc._load()["env"] == "production", "字段类型错误保留 LKG"
    assert sc.is_production() is True
    _write_config(path, {"env": "production", "jwt": {"secret_keys": 123, "kid_current": "k1"}})
    assert sc._load()["env"] == "production", "嵌套字段类型错误保留 LKG"
    assert sc.get_jwt_secret_keys().startswith("k1:")

    # 直接注入的 _config 类型错误：getter 安全返回默认值
    monkeypatch.setattr(sc, "_config", {"env": 123, "jwt": "bad", "credential_keys": 42,
                                        "credential_kdf_salt": 7})
    assert sc.get_env() == "development"
    assert sc.get_jwt_secret_keys() == "" and sc.get_jwt_kid_current() == ""
    assert sc._kdf_salt() == sc.CREDENTIAL_KDF_SALT
    assert sc.get_credential_keys()


def test_external_config_injection_not_overwritten_by_watcher(hot_config, monkeypatch):
    """外部直接写 _config（既有测试 monkeypatch 方式）不被文件热重载覆盖。"""
    monkeypatch.setattr(sc, "_config", {"env": "production"})
    _write_config(hot_config, {"env": "development"})

    assert sc.get_env() == "production"
    assert sc.reload_if_changed() is False


def test_pool_parse_caches_cleared_on_reload(hot_config):
    """配置重载（reload / reload_if_changed）清空池解析 LRU 缓存。"""
    path = hot_config
    _write_config(path, {"jwt": {"secret_keys": f"k1:{_SECRET_A}", "kid_current": "k1"}})
    sc._load()
    assert sc._jwt_secret_pool() == {"k1": _SECRET_A}
    sc.parse_secret_pool(f"x:{_SECRET_A}", "unit_test_pool")
    assert sc._jwt_secret_pool_cached.cache_info().currsize == 1
    assert sc._parse_secret_pool_cached.cache_info().currsize == 1

    sc.reload()
    assert sc._jwt_secret_pool_cached.cache_info().currsize == 0
    assert sc._parse_secret_pool_cached.cache_info().currsize == 0

    assert sc._jwt_secret_pool() == {"k1": _SECRET_A}
    sc.parse_secret_pool(f"x:{_SECRET_A}", "unit_test_pool")
    _write_config(path, {"jwt": {"secret_keys": f"k2:{_SECRET_B}", "kid_current": "k2"}})
    assert sc.reload_if_changed() is True
    assert sc._jwt_secret_pool_cached.cache_info().currsize == 0
    assert sc._parse_secret_pool_cached.cache_info().currsize == 0
    assert sc._jwt_secret_pool() == {"k2": _SECRET_B}


def test_delete_or_bad_json_keeps_production_jwt_pool_last_known_good(hot_config):
    """生产配置（env=production + jwt 池）失效期间保留池/生产判据，不退化到 env/dev。"""
    path = hot_config
    _write_config(path, {"env": "production", "jwt": {
        "secret_keys": f"k1:{_SECRET_A}", "kid_current": "k1"}})
    t_old = ju.create_access_token("1", "alice", 1)
    assert ju.verify_access_token(t_old)["kid"] == "k1"
    assert ju.validate_jwt_secret() is True

    path.unlink()
    assert sc._load()["env"] == "production"
    assert sc.is_production() is True
    assert ju.validate_jwt_secret() is True
    assert ju.verify_access_token(t_old)["kid"] == "k1"

    _write_config(path, text="{bad-json")
    assert sc.reload_if_changed() is True
    assert sc.is_production() is True
    assert ju.verify_access_token(t_old)["kid"] == "k1"
    assert ju.validate_jwt_secret() is True

    _write_config(path, {"env": "production", "jwt": {
        "secret_keys": f"k2:{_SECRET_B}", "kid_current": "k2"}})
    assert sc.reload_if_changed() is True
    t_new = ju.create_access_token("2", "alice", 1)
    assert ju.verify_access_token(t_new)["kid"] == "k2"
    assert ju.verify_access_token(t_old) is None


# ── 用户 JWT 池热刷新 ─────────────────────────────────────────────────────

def test_user_jwt_pool_rotates_on_config_change(hot_config):
    """配置池热更新：新签发用新 kid；旧 kid 保留时旧 token 仍验，移除后失效。"""
    path = hot_config
    _write_config(path, {"jwt": {"secret_keys": f"u1:{_SECRET_A}", "kid_current": "u1"}})
    t_old = ju.create_access_token("1", "alice", 1)
    r_old = ju.create_refresh_token("1", "alice", 1)
    assert ju.verify_access_token(t_old)["kid"] == "u1"
    assert ju.verify_refresh_token(r_old)["kid"] == "u1"
    assert ju._get_signing_secret() == (_SECRET_A, "u1")

    _write_config(path, {"jwt": {
        "secret_keys": f"u1:{_SECRET_A},u2:{_SECRET_B}", "kid_current": "u2"}})
    t_new = ju.create_access_token("2", "alice", 1)
    r_new = ju.create_refresh_token("2", "alice", 1)
    assert ju.verify_access_token(t_new)["kid"] == "u2"
    assert ju.verify_refresh_token(r_new)["kid"] == "u2"
    assert ju._get_signing_secret() == (_SECRET_B, "u2")
    assert ju.verify_access_token(t_old)["kid"] == "u1", "旧 kid 保留在池内时旧 token 仍可验"
    assert ju.verify_refresh_token(r_old)["kid"] == "u1"

    _write_config(path, {"jwt": {"secret_keys": f"u2:{_SECRET_B}", "kid_current": "u2"}})
    assert ju.verify_access_token(t_old) is None
    assert ju.verify_refresh_token(r_old) is None
    assert ju.verify_access_token(t_new)["kid"] == "u2"
    assert ju.verify_refresh_token(r_new)["kid"] == "u2"

    path.unlink()
    # 文件消失按瞬时故障处理：保留上次成功配置（旧 kid 池仍在，tokens 不因删文件失效）；
    # 需要清空池时必须显式写空池配置（合法配置更新）。
    assert ju.verify_access_token(t_new)["kid"] == "u2"
    _write_config(path, {"jwt": {}})
    assert ju.verify_access_token(t_new) is None, "显式清空 jwt 池后 kid token 失效"


def test_user_pool_module_hooks_not_overwritten_without_config_change(hot_config, monkeypatch):
    """仅 monkeypatch 模块级池变量、配置未变时不得被刷新覆盖；配置变化后才重算。"""
    monkeypatch.setattr(ju, "_SIGNING_SECRET", "s" * 40, raising=False)
    monkeypatch.setattr(ju, "_SIGNING_KID", "k1", raising=False)
    monkeypatch.setattr(ju, "_SECRET_KEYS", {"k1": "s" * 40}, raising=False)

    assert ju._get_signing_secret() == ("s" * 40, "k1")
    assert ju._get_verify_secret("k1") == "s" * 40
    assert ju.validate_jwt_secret() is True

    _write_config(hot_config, {"jwt": {"secret_keys": f"k1:{_SECRET_A}", "kid_current": "k1"}})
    assert ju._get_signing_secret() == (_SECRET_A, "k1"), "配置侧变化后按快照刷新"
    assert ju._get_verify_secret("k1") == _SECRET_A


def test_jwt_secret_env_fallback_behavior_unchanged(hot_config, monkeypatch):
    """无配置池时仍走 JWT_SECRET 无 kid 旧行为；池出现后旧无 kid token 仍可验。"""
    monkeypatch.setattr(ju, "JWT_SECRET", _JWT_ENV_SECRET)
    t_env = ju.create_access_token("1", "bob", 1)
    payload = ju.verify_access_token(t_env)
    assert payload and payload["sub"] == "1" and "kid" not in payload
    assert ju._get_signing_secret() == (_JWT_ENV_SECRET, "")

    _write_config(hot_config, {"jwt": {"secret_keys": f"u1:{_SECRET_A}", "kid_current": "u1"}})
    t_pool = ju.create_access_token("2", "bob", 1)
    assert ju.verify_access_token(t_pool)["kid"] == "u1"
    assert ju.verify_access_token(t_env)["sub"] == "1", "无 kid 旧 token 仍按 JWT_SECRET 验"


# ── 管理端 / LLM broker 池热刷新 ─────────────────────────────────────────

def test_admin_jwt_pool_rotates_on_config_change(hot_config):
    """admin_jwt 轮换池热更新：新 admin token 用新 kid；旧 token 保留期可验、移除后失效。"""
    path = hot_config
    _write_config(path, {"admin_jwt": {
        "secret_keys": f"a1:{_ADMIN_A}", "kid_current": "a1"}})
    t_old = ju.create_access_token("1", "admin", 1, role="admin")
    r_old = ju.create_refresh_token("1", "admin", 1, role="admin")
    assert ju.verify_access_token(t_old)["kid"] == "a1"
    assert ju.verify_refresh_token(r_old)["kid"] == "a1"

    _write_config(path, {"admin_jwt": {
        "secret_keys": f"a1:{_ADMIN_A},a2:{_ADMIN_B}", "kid_current": "a2"}})
    t_new = ju.create_access_token("2", "admin", 1, role="admin")
    r_new = ju.create_refresh_token("2", "admin", 1, role="admin")
    assert ju.verify_access_token(t_new)["kid"] == "a2"
    assert ju.verify_refresh_token(r_new)["kid"] == "a2"
    assert ju.verify_access_token(t_old)["kid"] == "a1", "旧 admin kid 保留时旧 token 仍可验"
    assert ju.verify_refresh_token(r_old)["kid"] == "a1"

    _write_config(path, {"admin_jwt": {
        "secret_keys": f"a2:{_ADMIN_B}", "kid_current": "a2"}})
    assert ju.verify_access_token(t_old) is None
    assert ju.verify_refresh_token(r_old) is None
    assert ju.verify_access_token(t_new)["kid"] == "a2"
    assert ju.verify_refresh_token(r_new)["kid"] == "a2"


def test_llm_broker_pool_rotates_on_config_change(hot_config):
    """llm_broker 池热更新：新票用新 key；旧 key 保留时旧票仍可验，移除后失效。"""
    from src.domains.runtime.agents.sandbox import token as tk

    path = hot_config
    _write_config(path, {"llm_broker": {
        "secret_keys": f"b1:{_BROKER_A}", "kid_current": "b1"}})
    old_ticket = tk.issue_proxy_token("task-old", "hermes")
    assert tk._token_secret() == _BROKER_A.encode()
    assert tk._verify_local(old_ticket) == ("task-old", "hermes")

    _write_config(path, {"llm_broker": {
        "secret_keys": f"b1:{_BROKER_A},b2:{_BROKER_B}", "kid_current": "b2"}})
    new_ticket = tk.issue_proxy_token("task-new", "hermes")
    assert tk._token_secret() == _BROKER_B.encode()
    assert tk._verify_local(new_ticket) == ("task-new", "hermes")
    assert tk._verify_local(old_ticket) == ("task-old", "hermes"), "旧 key 保留时旧票仍可验"

    _write_config(path, {"llm_broker": {
        "secret_keys": f"b2:{_BROKER_B}", "kid_current": "b2"}})
    with pytest.raises(tk.TokenError):
        tk._verify_local(old_ticket)
    assert tk._verify_local(new_ticket) == ("task-new", "hermes")


def test_unreadable_or_deleted_config_keeps_production_and_admin_fails_closed(hot_config):
    """security.json 写坏/删除后生产判据不降级；管理端无独立密钥时签发 fail-closed 抛错。"""
    path = hot_config
    _write_config(path, {"env": "production"})
    assert sc.is_production() is True

    for mutate in ("malformed", "delete"):
        if mutate == "malformed":
            _write_config(path, text="{not-json")
        else:
            path.unlink()
        assert sc.reload_if_changed() is True
        assert sc.is_production() is True, f"{mutate}: 不得降级为开发模式"
        assert sc.dev_envelope_forbidden_reasons(), f"{mutate}: 生产判据应保留"
        ju._clear_admin_key_caches()
        with pytest.raises(RuntimeError):
            ju.create_access_token("1", "admin", 1, role="admin")
        # 恢复合法配置后可继续工作
        _write_config(path, {"env": "production"})
        assert sc.reload_if_changed() is True
        assert sc.is_production() is True
