"""复审修复回归测试：env 快照状态判定、跨任务状态、生产判据与 allow 开关。"""
import asyncio
import base64
import hashlib

import pytest

from src.domains.runtime.engine.env_extra_security import resolve_env_extra_snapshot
from src.domains.runtime.engine.client import RuntimeClient


@pytest.fixture(autouse=True)
def _reset_admin_jwt_key_cache():
    """管理端 JWT 解析/校验缓存逐用例清空（按原始配置值键控，避免跨用例命中）。"""
    from src.kernel.auth_sdk import jwt_utils as ju
    ju._clear_admin_key_caches()
    yield
    ju._clear_admin_key_caches()


def test_snapshot_helper_reports_failure_status():
    env, ok, status = resolve_env_extra_snapshot("enc:v1:unknownkid:aaaa:bbbb")
    assert env == {} and ok is False and status


def test_snapshot_helper_accepts_dict_and_empty():
    assert resolve_env_extra_snapshot({"A": "1"}) == ({"A": "1"}, True, "")
    assert resolve_env_extra_snapshot("") == ({}, True, "")


def test_client_env_methods_do_not_keep_stale_state():
    class _Dummy:
        pass

    d = _Dummy()

    async def _ok(method, path, body=None, retries=4, error_sink=None):
        return {"env": {"A": "1"}, "env_extra_included": True, "env_extra_plain": {"B": "2"}}

    d._request = _ok
    assert asyncio.run(RuntimeClient.get_task_env_with_extra(d, "t1")) == ({"A": "1"}, True, {"B": "2"})

    async def _fail(method, path, body=None, retries=4, error_sink=None):
        return None

    d._request = _fail
    # 第二次请求失败不得复用第一次的明文快照
    assert asyncio.run(RuntimeClient.get_task_env_with_extra(d, "t2")) == ({}, False, {})
    assert asyncio.run(RuntimeClient.get_task_env_full_with_extra(d, "t3"))[1:] == (False, {})


def test_allow_dev_envelope_does_not_bypass_llm_token_secret(monkeypatch):
    monkeypatch.setenv("GRAPE_ALLOW_DEV_ENVELOPE", "1")
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.delenv("GRAPE_LLM_TOKEN_SECRET", raising=False)
    from src.domains.runtime.agents.sandbox import token
    with pytest.raises(RuntimeError):
        token._token_secret()


def test_admin_secret_required_under_prod_criteria(monkeypatch):
    from src.kernel.auth_sdk import jwt_utils as ju
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    with pytest.raises(RuntimeError):
        ju.create_access_token("1", "admin", 1, role="admin")
    monkeypatch.setenv("ADMIN_JWT_SECRET", "x" * 40)
    tok = ju.create_access_token("1", "admin", 1, role="admin")
    assert ju.verify_access_token(tok)["role"] == "admin"


def test_select_signing_kid_excludes_legacy_derived_in_prod():
    import pytest
    from src.domains.mgmt.auth.credential_crypto import KeyringConfigError, _select_signing_kid
    assert _select_signing_kid(["dev", "derived-1234abcd", "hkdf2-12345678", "prod1"], True) == "prod1"
    assert _select_signing_kid(["derived", "prod1"], True) == "prod1"
    with pytest.raises(KeyringConfigError):
        _select_signing_kid(["hkdf2-12345678"], True)


def test_startup_credential_error_under_prod_dsn(monkeypatch):
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_load", lambda: {})
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.delenv("GRAPE_ALLOW_DEV_ENVELOPE", raising=False)
    monkeypatch.delenv("GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY", raising=False)
    assert "凭据" in sc.credential_keys_startup_error()


def test_included_empty_snapshot_is_treated_as_snapshot():
    from src.domains.runtime.engine.env_extra_security import use_api_env_snapshot
    assert use_api_env_snapshot(True, {}) == ({}, True)
    assert use_api_env_snapshot(False, {"A": "1"}) == ({}, False)


def test_derived_emergency_switch_allows_encrypt_end_to_end(monkeypatch):
    from src.kernel import security_config as sc
    from src.domains.mgmt.auth import credential_crypto as cc
    monkeypatch.setattr(sc, "_config", None)
    monkeypatch.setattr(cc, "_loaded", False)
    monkeypatch.setattr(cc, "_current_key_id", "")
    monkeypatch.setattr(cc, "_keys", {})
    monkeypatch.setattr(cc, "_last_ordered", [])
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("JWT_SECRET", "x" * 40)
    monkeypatch.setenv("GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY", "1")
    sealed = cc.encrypt("secret")
    assert sealed.startswith("hkdf2-"), sealed[:20]
    assert cc.decrypt(sealed) == "secret"


def test_admin_jwt_startup_error_under_prod(monkeypatch):
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_load", lambda: {})
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("JWT_SECRET", "j" * 64)
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    assert sc.admin_jwt_startup_error()
    monkeypatch.setenv("ADMIN_JWT_SECRET", "y" * 40)
    assert sc.admin_jwt_startup_error() == ""


def test_admin_jwt_startup_error_allows_distinct_secret(monkeypatch):
    """独立随机密钥：与 JWT_SECRET、jwt.secret_keys 都不同 → 通过。"""
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_load", lambda: {"jwt": {"secret_keys": "k1:" + "p" * 40}})
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("JWT_SECRET", "j" * 64)
    monkeypatch.setenv("ADMIN_JWT_SECRET", "x" * 40)
    assert sc.admin_jwt_startup_error() == ""


def test_admin_jwt_startup_error_rejects_jwt_secret_reuse(monkeypatch):
    """ADMIN_JWT_SECRET 直接复用 JWT_SECRET → 持有 JWT_SECRET 即可伪造管理员 token。"""
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_load", lambda: {})
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("JWT_SECRET", "j" * 64)
    monkeypatch.setenv("ADMIN_JWT_SECRET", "j" * 64)
    msg = sc.admin_jwt_startup_error()
    assert "JWT_SECRET" in msg and "独立" in msg, msg


@pytest.mark.parametrize("pool_raw,admin", [
    ("k1:" + "p" * 40 + ",k2:" + "q" * 40, "q" * 40),
    ("r" * 40, "r" * 40),
])
def test_admin_jwt_startup_error_rejects_jwt_pool_secret_reuse(monkeypatch, pool_raw, admin):
    """ADMIN_JWT_SECRET 复用 security.json jwt.secret_keys 的 secret（含无 kid 裸 secret）→ 报错。"""
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_load", lambda: {"jwt": {"secret_keys": pool_raw}})
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("JWT_SECRET", "j" * 64)
    monkeypatch.setenv("ADMIN_JWT_SECRET", admin)
    msg = sc.admin_jwt_startup_error()
    assert "jwt.secret_keys" in msg, msg


# ── admin_jwt 轮换池启动门禁（config 优先，env 仍校验）─────────────────────

def test_admin_jwt_startup_error_config_pool_valid(monkeypatch):
    """admin_jwt 轮换池 + 合法 kid_current：生产判据下通过，无需 env ADMIN_JWT_SECRET。"""
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_load", lambda: {"admin_jwt": {
        "secret_keys": "k1:" + "a" * 40 + ",k2:" + "b" * 40,
        "kid_current": "k2",
    }})
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("JWT_SECRET", "j" * 64)
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    assert sc.admin_jwt_startup_error() == ""


@pytest.mark.parametrize("kid_current", ["", "k-missing"])
def test_admin_jwt_startup_error_config_pool_requires_valid_kid_current(monkeypatch, kid_current):
    """池非空时 kid_current 缺失或不在池内 → 门禁报错，不静默回退 env。"""
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_load", lambda: {"admin_jwt": {
        "secret_keys": "k1:" + "a" * 40, "kid_current": kid_current,
    }})
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("ADMIN_JWT_SECRET", "x" * 40)
    msg = sc.admin_jwt_startup_error()
    assert "kid_current" in msg, msg


@pytest.mark.parametrize("pool_raw", [
    "k1:" + "a" * 31,
    "k1:" + "a" * 40 + ",k1:" + "b" * 40,
    "no-kid-prefix-" + "a" * 40,
])
def test_admin_jwt_startup_error_config_pool_rejects_short_or_malformed(
        monkeypatch, pool_raw):
    """池内 secret 过短 / kid 重复 / 缺 kid: 前缀 → 门禁报错。"""
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_load", lambda: {"admin_jwt": {
        "secret_keys": pool_raw, "kid_current": "k1",
    }})
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    msg = sc.admin_jwt_startup_error()
    assert "admin_jwt.secret_keys" in msg, msg


def test_admin_jwt_startup_error_config_pool_rejects_jwt_secret_reuse(monkeypatch):
    """池内 secret 复用 env JWT_SECRET → 门禁报错（持有 JWT_SECRET 可伪造管理员 token）。"""
    from src.kernel import security_config as sc
    shared = "j" * 64
    monkeypatch.setattr(sc, "_load", lambda: {"admin_jwt": {
        "secret_keys": "k1:" + shared, "kid_current": "k1",
    }})
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("JWT_SECRET", shared)
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    msg = sc.admin_jwt_startup_error()
    assert "JWT_SECRET" in msg and "admin_jwt.secret_keys[k1]" in msg, msg


def test_admin_jwt_startup_error_config_pool_rejects_jwt_pool_secret_reuse(monkeypatch):
    """池内 secret 复用 security.json jwt.secret_keys 的 secret → 门禁报错。"""
    from src.kernel import security_config as sc
    shared = "p" * 40
    monkeypatch.setattr(sc, "_load", lambda: {
        "jwt": {"secret_keys": "u1:" + shared},
        "admin_jwt": {"secret_keys": "k1:" + shared, "kid_current": "k1"},
    })
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("JWT_SECRET", "j" * 64)
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    msg = sc.admin_jwt_startup_error()
    assert "jwt.secret_keys" in msg and "admin_jwt.secret_keys[k1]" in msg, msg


@pytest.mark.parametrize("env_admin,phrase", [
    ("short", "过短"),
    ("j" * 64, "JWT_SECRET"),
])
def test_admin_jwt_startup_error_rejects_weak_or_reused_env_even_with_pool(
        monkeypatch, env_admin, phrase):
    """轮换池合法也不放过 env 回退密钥：设置即校验（弱值 / 复用 JWT_SECRET 都拒绝）。"""
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_load", lambda: {"admin_jwt": {
        "secret_keys": "k1:" + "a" * 40, "kid_current": "k1",
    }})
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("JWT_SECRET", "j" * 64)
    monkeypatch.setenv("ADMIN_JWT_SECRET", env_admin)
    msg = sc.admin_jwt_startup_error()
    assert "ADMIN_JWT_SECRET" in msg and phrase in msg, msg


def test_admin_jwt_startup_error_mentions_pool_guidance_without_any_config(monkeypatch):
    """生产判据下轮换池与 env 都未配置 → 门禁报错并提示两项配置方式。"""
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_load", lambda: {})
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("JWT_SECRET", "j" * 64)
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    msg = sc.admin_jwt_startup_error()
    assert "admin_jwt.secret_keys" in msg and "ADMIN_JWT_SECRET" in msg, msg


# ── R-06：凭据独立密钥材料校验（dev 公钥/env base64/池材料）与 kid 规范化 ──

def test_credential_key_material_error_for_dev_public_key_and_families(monkeypatch):
    """独立 kid 复用内置 dev 公钥 b\"0\"*32 报错；dev/derived 家族返回空串交调用方。"""
    from src.kernel import security_config as sc
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.setattr(sc, "_load", lambda: {})

    msg = sc.credential_key_material_error_for("ck1", b"0" * 32)
    assert "ck1" in msg and "dev" in msg and "公开" in msg, msg
    assert sc.credential_key_material_error_for("dev", b"0" * 32) == ""
    assert sc.credential_key_material_error_for("dev ", b"0" * 32) == ""
    assert sc.credential_key_material_error_for("derived-12345678", b"0" * 32) == ""
    assert sc.credential_key_material_error_for("hkdf2-12345678", b"0" * 32) == ""
    assert sc.credential_key_material_error_for("ck1", b"r" * 32) == ""


@pytest.mark.parametrize("secret,material,phrase", [
    ("s" * 32, b"s" * 32, "原文字节"),
    (base64.b64encode(b"t" * 32).decode(), b"t" * 32, "base64 解码"),
    ("j" * 40, hashlib.sha256(("j" * 40).encode()).digest(), "派生结果相同"),
])
def test_credential_key_material_error_for_jwt_secret_materials(
        monkeypatch, secret, material, phrase):
    """env JWT_SECRET 的原文/base64/sha256/HKDF 候选都不得被独立凭据 kid 复用。"""
    from src.kernel import security_config as sc
    monkeypatch.setenv("JWT_SECRET", secret)
    monkeypatch.setattr(sc, "_load", lambda: {})
    msg = sc.credential_key_material_error_for("ck1", material)
    assert msg and "JWT_SECRET" in msg and phrase in msg, msg

    # HKDF 派生候选（同 secret）
    hkdf = sc.credential_key_from_jwt_secret(secret)
    msg = sc.credential_key_material_error_for("ck1", hkdf)
    assert msg and "JWT_SECRET" in msg and "HKDF" in msg, msg


def test_credential_key_material_error_for_jwt_pool_materials(monkeypatch):
    """jwt.secret_keys 的原文/base64 材料被独立凭据 kid 复用时同样报错。"""
    from src.kernel import security_config as sc
    monkeypatch.delenv("JWT_SECRET", raising=False)
    pool_secret = "p" * 40
    monkeypatch.setattr(sc, "_load", lambda: {
        "jwt": {"secret_keys": f"j1:{pool_secret},j2:{base64.b64encode(b'q' * 32).decode()}"}})
    msg = sc.credential_key_material_error_for("ck1", b"q" * 32)
    assert msg and "jwt.secret_keys" in msg and "base64 解码" in msg, msg
    msg = sc.credential_key_material_error_for("ck1", hashlib.sha256(pool_secret.encode()).digest())
    assert msg and "jwt.secret_keys" in msg and "派生结果相同" in msg, msg


@pytest.mark.parametrize("ring,needle", [
    ("ck1:" + base64.b64encode(b"0" * 32).decode(), "dev"),
    (":" + base64.b64encode(b"r" * 32).decode(), "kid 为空"),
    (" :" + base64.b64encode(b"r" * 32).decode(), "kid 为空"),
    ("de v:" + base64.b64encode(b"r" * 32).decode(), "非法字符"),
    ("ck1:###", "base64"),
    ("ck1:" + base64.b64encode(b"short").decode(), "32 字节"),
])
def test_credential_startup_gate_rejects_dev_key_and_malformed_kids(monkeypatch, ring, needle):
    """R-06：启动门禁拒绝独立 kid 复用 dev 公钥，以及空/空格/非法 kid 与坏密钥项。"""
    from src.kernel import security_config as sc
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setattr(sc, "_load", lambda: {"credential_keys": ring})
    msg = sc.credential_keys_startup_error()
    assert msg and needle in msg, msg


def test_credential_startup_gate_accepts_independent_random_key(monkeypatch):
    """随机独立 kid/32 字节密钥仍正常通过启动门禁（不误伤）。"""
    from src.kernel import security_config as sc
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    key_b64 = base64.b64encode(b"z" * 32).decode()
    monkeypatch.setattr(sc, "_load", lambda: {"credential_keys": f"ck1:{key_b64}"})
    assert sc.credential_keys_startup_error() == ""


def test_cloud_retry_helper_keeps_legacy_client_contract():
    import asyncio
    from src.domains.runtime.engine import cloud_worker as cw

    class _Legacy:
        async def get_task_env_full(self, tid):
            return {"ok": 1}

    class _New:
        async def get_task_env_full_with_extra(self, tid):
            return {"ok": 2}, True, {"A": "1"}

    async def _log(*a, **k):
        return None

    r = asyncio.run(cw._get_task_env_with_retry(_Legacy(), "t", _log))
    assert len(r) == 3 and r[0] == {"ok": 1}
    extras = {}
    r2 = asyncio.run(cw._get_task_env_with_retry(_New(), "t", _log, extras))
    assert len(r2) == 3 and r2[0] == {"ok": 2}
    assert extras == {"env_extra_included": True, "env_extra_plain": {"A": "1"}}


def test_runtime_client_get_task_env_full_works_with_request_only_stub():
    class _Stub:
        async def _request(self, method, path, body=None, retries=4, error_sink=None):
            return {"env": {"A": "1"}, "env_extra_included": True, "env_extra_plain": {"B": "2"}}

    assert asyncio.run(RuntimeClient.get_task_env_full(_Stub(), "t1")) == {"A": "1"}
    assert asyncio.run(RuntimeClient.get_task_env(_Stub(), "t1")) == {"A": "1"}


def test_startup_admin_password_check_fails_closed_and_allows_clean(monkeypatch):
    """CS8-02：迁移后默认管理员口令门禁行为级覆盖：有错误抛 SystemExit，无错误放行。"""
    from src.api import db_setup, grape_server as gs

    monkeypatch.setattr(db_setup, "append_default_admin_password_error", lambda errors: None)
    gs._startup_admin_password_check()

    def _append(errors):
        errors.append("默认管理员口令 admin123 仍生效")

    monkeypatch.setattr(db_setup, "append_default_admin_password_error", _append)
    with pytest.raises(SystemExit) as exc:
        gs._startup_admin_password_check()
    assert "默认管理员口令" in str(exc.value)


def test_startup_gate_order_blocks_database_migration_on_config_failure(monkeypatch):
    """CS8-03：配置门禁先于 init_database；失败时迁移不被调用；顺序行为断言不读源码。"""
    import sys
    import types
    from src.api import grape_server as gs
    from src.kernel import db_registry as dr

    events = []
    monkeypatch.setattr(gs, "_startup_security_check",
                        lambda **kw: events.append(("pre", kw.get("include_admin_password_policy"))))
    monkeypatch.setattr(dr, "assert_role_database",
                        lambda role: events.append(("role", role)))
    monkeypatch.setattr(gs, "init_database", lambda: events.append("init"))
    monkeypatch.setattr(dr, "warn_domain_table_residency",
                        lambda role: events.append(("warn", role)))
    monkeypatch.setattr(gs, "_load_accounts", lambda: events.append("load"))
    fake_sandbox = types.ModuleType("src.domains.mgmt.sandbox_schema")
    fake_sandbox.ensure_sandbox_config_tables = lambda: events.append("sandbox")
    monkeypatch.setitem(sys.modules, "src.domains.mgmt.sandbox_schema", fake_sandbox)
    monkeypatch.setattr(gs, "_startup_admin_password_check", lambda: events.append("post"))

    gs._bootstrap_mgmt_database_and_gates()
    assert events == [("pre", False), ("role", "mgmt"), "init",
                      ("warn", "mgmt"), "load", "sandbox", "post"]

    aborted = []

    def _reject(**kwargs):
        aborted.append("pre")
        raise SystemExit("配置门禁失败")

    monkeypatch.setattr(gs, "_startup_security_check", _reject)
    monkeypatch.setattr(gs, "init_database", lambda: aborted.append("init"))
    with pytest.raises(SystemExit):
        gs._bootstrap_mgmt_database_and_gates()
    assert aborted == ["pre"]


def test_legacy_main_gate_precedes_db_init_and_blocks(monkeypatch):
    """单进程入口：配置门禁先于 init_database；失败时迁移不被调用，默认口令门禁在 lifespan 后置。"""
    from src.api import main as m

    events = []
    monkeypatch.setattr(m, "_startup_security_check",
                        lambda **kw: events.append(("pre", kw.get("include_admin_password_policy"))))
    monkeypatch.setattr(m, "init_database", lambda: events.append("init"))
    monkeypatch.setattr(m, "_load_accounts", lambda: events.append("load"))
    m._bootstrap_legacy_database_and_gates()
    assert events == [("pre", False), "init", "load"]

    aborted = []

    def _reject(**kwargs):
        aborted.append("pre")
        raise SystemExit("配置门禁失败")

    monkeypatch.setattr(m, "_startup_security_check", _reject)
    monkeypatch.setattr(m, "init_database", lambda: aborted.append("init"))
    with pytest.raises(SystemExit):
        m._bootstrap_legacy_database_and_gates()
    assert aborted == ["pre"]

    from src.api import db_setup
    monkeypatch.setattr(db_setup, "append_default_admin_password_error", lambda errors: None)
    m._startup_admin_password_check()

    def _append(errors):
        errors.append("默认管理员口令 admin123 仍生效")

    monkeypatch.setattr(db_setup, "append_default_admin_password_error", _append)
    with pytest.raises(SystemExit) as exc:
        m._startup_admin_password_check()
    assert "默认管理员口令" in str(exc.value)
