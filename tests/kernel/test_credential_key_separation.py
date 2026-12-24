"""凭据密钥分离（HKDF）+ 存量迁移 011 的公开行为。

锁定两件事：
  ① 凭据信封密钥与 JWT 签名密钥**分离**：派生改 HKDF-SHA256（盐 + info 域分隔），
     kid=``hkdf2-<8hex>``；生产判据命中时拒绝派生（fail-closed），应急须显式开关；
  ② 存量数据可迁移：历史 kid（``derived`` / ``derived-<8hex>`` / ``dev``）仍能解密（只读兼容），
    迁移脚本把它们重封到独立 credential_keys，且幂等。

背景：旧实现 AES 密钥 = sha256(JWT_SECRET)，泄露 JWT_SECRET（容器里读 /proc/1/environ）
即可解密 sessions.db 里的 bot token / PAT。
"""
from __future__ import annotations

import base64
import hashlib
import json
import sqlite3

import pytest

from src.kernel import security_config as sc
import src.domains.mgmt.auth.credential_crypto as cc

REAL_KEY_B64 = base64.b64encode(b"k" * 32).decode()   # 独立 credential_keys（k1）
JWT_SECRET = "j" * 64


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    """判据输入与密钥环全部显式控制（_load_keys 有进程级 latch）。"""
    for name in ("GRAPE_DSN_RUNTIME", "GRAPE_DSN_MGMT", "GRAPE_DSN_INSIGHT",
                 "DEVOPS_DB_URL", "DEVOPS_DB_NAME", "GRAPE_RUNTIME_DB_NAME",
                 "DEVOPS_DB_HOST", "DEVOPS_DB_PATH", "DEVOPS_DB_BACKEND",
                 "GRAPE_HOST_ENV", "GRAPE_ALLOW_DEV_ENVELOPE",
                 "GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY", "JWT_SECRET", "ADMIN_JWT_SECRET",
                 "GRAPE_FORBID_DERIVED_CREDENTIAL_READ"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sc, "_config", None)
    monkeypatch.setattr(sc, "_DB_BACKEND_CONFIG_PATH", str(tmp_path / "no-db-backend.json"))
    _reset_ring(monkeypatch)
    yield
    _reset_ring(monkeypatch)


def _reset_ring(monkeypatch):
    monkeypatch.setattr(cc, "_loaded", False)
    monkeypatch.setattr(cc, "_current_key_id", "")
    monkeypatch.setattr(cc, "_keys", {})
    monkeypatch.setattr(cc, "_last_ordered", [])
    monkeypatch.setattr(cc, "_last_invalid", [])
    monkeypatch.setattr(cc, "_legacy_warned", False)
    monkeypatch.setattr(cc, "_forbid_derived_warned", False)


def _no_credential_keys(monkeypatch):
    monkeypatch.setattr(sc, "_load", lambda: {})


def _explicit_key(monkeypatch, kid: str = "k1"):
    monkeypatch.setattr(sc, "_load", lambda: {"credential_keys": f"{kid}:{REAL_KEY_B64}"})


# ---------- ① KDF 与密钥分离 ----------

def test_derived_kid_uses_hkdf_namespace(monkeypatch):
    """派生 kid 必须是 hkdf2-<8hex>：与旧 sha256 kid 分属不同命名空间。"""
    _no_credential_keys(monkeypatch)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    kid, b64 = sc.get_credential_keys().split(":", 1)
    assert kid.startswith("hkdf2-") and len(kid) == len("hkdf2-") + 8
    key = base64.b64decode(b64)
    assert len(key) == 32
    assert key.hex()[:8] == kid[len("hkdf2-"):], "kid 后缀必须能区分密钥字节"
    assert key != hashlib.sha256(JWT_SECRET.encode()).digest(), "不得再用单轮 sha256"


def test_two_secrets_give_two_kids(monkeypatch):
    """两台主机 JWT_SECRET 不同 → kid 不同（否则解不开也无法归因）。"""
    _no_credential_keys(monkeypatch)
    monkeypatch.setenv("JWT_SECRET", "a" * 40)
    k1 = sc.get_credential_keys().split(":", 1)[0]
    monkeypatch.setenv("JWT_SECRET", "b" * 40)
    k2 = sc.get_credential_keys().split(":", 1)[0]
    assert k1 != k2


def test_install_salt_separates_derivation(monkeypatch):
    """security.json credential_kdf_salt 改变 → 派生密钥改变（安装级隔离）。"""
    monkeypatch.setattr(sc, "_load", lambda: {})
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    k_default = sc.credential_key_from_jwt_secret(JWT_SECRET)
    monkeypatch.setattr(sc, "_load", lambda: {"credential_kdf_salt": "install-A"})
    k_a = sc.credential_key_from_jwt_secret(JWT_SECRET)
    monkeypatch.setattr(sc, "_load", lambda: {"credential_kdf_salt": "install-B"})
    k_b = sc.credential_key_from_jwt_secret(JWT_SECRET)
    assert len({k_default, k_a, k_b}) == 3


def test_hkdf_matches_rfc5869_vector():
    """KDF 实现必须真的是 RFC 5869 HKDF-SHA256（用例 1 的 OKM）。"""
    ikm = bytes.fromhex("0b" * 22)
    salt = bytes.fromhex("000102030405060708090a0b0c")
    info = bytes.fromhex("f0f1f2f3f4f5f6f7f8f9")
    okm = sc._hkdf_sha256(ikm, salt, info, 42)
    assert okm.hex() == ("3cb25f25faacd57a90434f64d0362f2a"
                         "2d2d0a90cf1a5a4c5db02d56ecc4c5bf"
                         "34007208d5b887185865")


def test_production_refuses_derivation(monkeypatch):
    """生产判据命中且未显式放行 → 拒绝从 JWT_SECRET 派生（fail-closed）。"""
    _no_credential_keys(monkeypatch)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    with pytest.raises(RuntimeError) as ei:
        sc.get_credential_keys()
    assert "JWT_SECRET" in str(ei.value) and "credential_keys" in str(ei.value)


def test_production_override_allows_derivation_for_migration_window(monkeypatch):
    _no_credential_keys(monkeypatch)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY", "1")
    kid, _ = sc.get_credential_keys().split(":", 1)
    assert kid.startswith("hkdf2-")


def test_production_derivation_stays_forbidden_when_dev_override_set(monkeypatch):
    """GRAPE_ALLOW_DEV_ENVELOPE=1 只能放行 dev 信封，不能顺带放行 JWT_SECRET 派生。"""
    _no_credential_keys(monkeypatch)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv("GRAPE_ALLOW_DEV_ENVELOPE", "1")
    with pytest.raises(RuntimeError) as ei:
        sc.get_credential_keys()
    assert "JWT_SECRET" in str(ei.value)


def test_legacy_derived_kid_readable_from_ring_without_env_secret(monkeypatch):
    """历史 derived-<8hex> 可按真实 kid 配在环里，不依赖 env JWT_SECRET。"""
    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    kid = "derived-" + legacy.hex()[:8]
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"k1:{REAL_KEY_B64},{kid}:{base64.b64encode(legacy).decode()}"})
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    import secrets as _secrets
    nonce = _secrets.token_bytes(12)
    ct = AESGCM(legacy).encrypt(nonce, b"bot-token-legacy", None)
    env = f"{kid}:{base64.b64encode(nonce).decode()}:{base64.b64encode(ct).decode()}"
    assert cc.decrypt(env) == "bot-token-legacy"


def test_salt_change_is_detected_by_startup_pin(tmp_path, monkeypatch):
    """改盐后旧 hkdf2 信封会解不开：启动自检按 pin 文件告警。"""
    pin = tmp_path / "salt.pin"
    monkeypatch.setenv("GRAPE_CREDENTIAL_KDF_SALT_PIN", str(pin))
    monkeypatch.setattr(sc, "_load", lambda: {})
    assert sc.check_kdf_salt_pin() == ""
    assert pin.is_file()
    monkeypatch.setattr(sc, "_load", lambda: {"credential_kdf_salt": "another-salt"})
    msg = sc.check_kdf_salt_pin()
    assert "credential_kdf_salt" in msg and "hkdf2-" in msg


def test_explicit_credential_keys_unaffected_by_production(monkeypatch):
    """显式独立密钥在同样判据下照常可用（不误伤生产写路径）。"""
    _explicit_key(monkeypatch)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    assert sc.get_credential_keys() == f"k1:{REAL_KEY_B64}"


# ---------- ①b 生产判据补齐 + 启动门禁密钥独立性 ----------

def test_devops_db_url_hits_prod_criteria_and_startup_gate(monkeypatch):
    """DEVOPS_DB_URL 是真实连接来源：DSN 带 prod 库名时必须命中判据与启动门禁。"""
    _no_credential_keys(monkeypatch)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("DEVOPS_DB_URL", "mysql://u:***@127.0.0.1:3306/sample_prod_db")

    reasons = sc.dev_envelope_forbidden_reasons()
    assert any("DEVOPS_DB_URL" in r for r in reasons), reasons
    assert "凭据" in sc.credential_keys_startup_error()


@pytest.mark.parametrize("mysql,field", [
    ({"host": "prod-db-01", "database": "grape_db"}, "mysql.host"),
    ({"host": "127.0.0.1", "database": "sample_prod_db"}, "mysql.database"),
])
def test_db_backend_config_prod_marker_hits_criteria(tmp_path, monkeypatch, mysql, field):
    """configs/db-backend.json 的 mysql.host / mysql.database 同样能命中生产判据。"""
    path = tmp_path / "db-backend.json"
    path.write_text(json.dumps({"backend": "mysql", "mysql": mysql}), encoding="utf-8")
    monkeypatch.setattr(sc, "_DB_BACKEND_CONFIG_PATH", str(path))
    monkeypatch.setattr(sc, "_load", lambda: {})

    reasons = sc.dev_envelope_forbidden_reasons()
    assert any("db-backend.json" in r and field in r for r in reasons), reasons


def test_broken_or_missing_db_backend_config_is_tolerated(tmp_path, monkeypatch):
    """db-backend.json 缺失/坏 JSON 不得让判据收集抛异常或误报命中。"""
    monkeypatch.setattr(sc, "_load", lambda: {})
    monkeypatch.setattr(sc, "_DB_BACKEND_CONFIG_PATH", str(tmp_path / "missing.json"))
    assert not any("db-backend.json" in r for r in sc.dev_envelope_forbidden_reasons())

    broken = tmp_path / "db-backend.json"
    broken.write_text("{not-json", encoding="utf-8")
    monkeypatch.setattr(sc, "_DB_BACKEND_CONFIG_PATH", str(broken))
    assert not any("db-backend.json" in r for r in sc.dev_envelope_forbidden_reasons())

    broken.write_text(json.dumps({"mysql": ["not-a-dict"]}), encoding="utf-8")
    assert not any("db-backend.json" in r for r in sc.dev_envelope_forbidden_reasons())


@pytest.mark.parametrize("derive", [
    lambda secret: hashlib.sha256(secret.encode()).digest(),
    lambda secret: sc.credential_key_from_jwt_secret(secret),
])
def test_startup_gate_rejects_credential_key_equal_to_jwt_secret_derivation(monkeypatch, derive):
    """换个 kid 名但材料等于 JWT_SECRET 派生结果 → 启动门禁报错（不算密钥分离）。"""
    monkeypatch.setattr(sc, "_load", lambda: {})
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    key_b64 = base64.b64encode(derive(JWT_SECRET)).decode()
    monkeypatch.setattr(sc, "_load", lambda: {"credential_keys": f"ck1:{key_b64}"})

    msg = sc.credential_keys_startup_error()
    assert "JWT_SECRET" in msg and "派生结果相同" in msg, msg


def test_startup_gate_accepts_independent_key_against_jwt_secret(monkeypatch):
    """环内是独立随机密钥时，env JWT_SECRET 存在且生产判据命中也不得误报。"""
    _explicit_key(monkeypatch)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")

    assert sc.credential_keys_startup_error() == ""


def test_startup_gate_allows_legacy_rollback_kid_next_to_independent_key(monkeypatch):
    """回滚期环内保留旧派生 kid（材料等于当前派生结果）时，独立签发 kid 仍应通过。

    旧派生条目只读、不参与签发；迁移完成后 011 会重封存量并可由运维移除。
    """
    legacy_b64 = base64.b64encode(hashlib.sha256(JWT_SECRET.encode()).digest()).decode()
    monkeypatch.setattr(
        sc, "_load",
        lambda: {"credential_keys": f"k1:{REAL_KEY_B64},derived-{hashlib.sha256(JWT_SECRET.encode()).hexdigest()[:8]}:{legacy_b64}"})
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")

    assert sc.credential_keys_startup_error() == ""


def test_startup_gate_rejects_credential_key_equal_to_jwt_secret_raw(monkeypatch):
    """env JWT_SECRET 原文恰为 32 字节且被直接当凭据密钥复用：启动门禁报错。"""
    secret = "s" * 32
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"ck1:{base64.b64encode(secret.encode()).decode()}"})
    monkeypatch.setenv("JWT_SECRET", secret)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")

    msg = sc.credential_keys_startup_error()

    assert "JWT_SECRET" in msg and "原文字节" in msg, msg


POOL_SECRET = "p" * 40
POOL_RAW_32 = "r" * 32
POOL_B64 = base64.b64encode(b"q" * 32).decode()


def _pool_key_material(kind: str) -> bytes:
    """把 jwt.secret_keys 的 secret 复用到凭据密钥的几种形态。"""
    if kind == "raw":
        return POOL_RAW_32.encode()
    if kind == "b64":
        return base64.b64decode(POOL_B64)
    if kind == "sha256":
        return hashlib.sha256(POOL_SECRET.encode()).digest()
    return sc.credential_key_from_jwt_secret(POOL_SECRET)


@pytest.mark.parametrize("entry,kind,phrase", [
    (f"j1:{POOL_RAW_32}", "raw", "原文字节相同"),
    (f"j2:{POOL_B64}", "b64", "base64 解码"),
    (f"j3:{POOL_SECRET}", "sha256", "派生结果相同"),
    (f"j4:{POOL_SECRET}", "hkdf", "派生结果相同"),
    (POOL_B64, "b64", "base64 解码"),
])
def test_startup_gate_rejects_credential_key_reusing_jwt_secret_pool(
        monkeypatch, entry, kind, phrase):
    """独立 kid 复用 jwt.secret_keys 的原文/base64/派生材料 → 启动门禁报错。

    最后一项是裸 secret（无 kid 前缀）：`_jwt_secret_pool` 同样按池条目解析。
    """
    monkeypatch.setattr(sc, "_load", lambda: {"jwt": {"secret_keys": entry}})
    credential_key = _pool_key_material(kind)
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"ck1:{base64.b64encode(credential_key).decode()}",
        "jwt": {"secret_keys": entry},
    })
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")

    msg = sc.credential_keys_startup_error()

    assert msg, "复用 jwt.secret_keys 材料必须被启动门禁拒绝"
    assert "jwt.secret_keys" in msg, msg
    assert phrase in msg, msg
    assert "ck1" in msg, msg
    assert base64.b64encode(credential_key).decode() not in msg and credential_key.hex() not in msg, \
        "错误文案不得泄露密钥值"


def test_startup_gate_accepts_independent_key_with_jwt_secret_pool(monkeypatch):
    """jwt.secret_keys 已配置但材料互不相关：独立随机密钥不得误报。"""
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"ck1:{REAL_KEY_B64}",
        "jwt": {"secret_keys": f"j1:{POOL_SECRET},j2:{POOL_B64}"},
    })
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")

    assert sc.credential_keys_startup_error() == ""


@pytest.mark.parametrize("kid,key,switch,ok", [
    ("dev", base64.b64encode(b"0" * 32).decode(), "GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY", False),
    ("hkdf2-12345678", REAL_KEY_B64, "GRAPE_ALLOW_DEV_ENVELOPE", False),
    ("dev", base64.b64encode(b"0" * 32).decode(), "GRAPE_ALLOW_DEV_ENVELOPE", True),
    ("hkdf2-12345678", REAL_KEY_B64, "GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY", True),
])
def test_startup_gate_requires_emergency_switch_matching_ring_family(
        monkeypatch, kid, key, switch, ok):
    """无独立 kid 时应急开关只放行环内实际存在的家族（开关互不串扰）。"""
    monkeypatch.setattr(sc, "_load", lambda: {"credential_keys": f"{kid}:{key}"})
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setenv(switch, "1")

    msg = sc.credential_keys_startup_error()
    if ok:
        assert msg == "", msg
    else:
        assert "独立" in msg, msg
        assert ("GRAPE_ALLOW_DEV_ENVELOPE" in msg
                or "GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY" in msg), msg


# ---------- ①c R-06：kid 规范化 + 运行时签发候选材料校验 ----------

def test_parse_keyring_strips_kids_and_rejects_empty_or_malformed():
    dev_b64 = base64.b64encode(b"0" * 32).decode()
    parsed, ordered, invalid = cc._parse_keyring(
        f"dev :{dev_b64}, k1 :{REAL_KEY_B64}, :{REAL_KEY_B64}, de v:{REAL_KEY_B64}")
    assert ordered == ["dev", "k1"], ordered
    assert parsed == {"dev": b"0" * 32, "k1": b"k" * 32}
    assert set(invalid) == {"#3(empty-kid)", "#4(bad-kid)"}, invalid


@pytest.mark.parametrize("credential_keys,ok", [
    (f":{REAL_KEY_B64}", False),
    (f" :{REAL_KEY_B64}", False),
    (f"de v:{REAL_KEY_B64}", False),
    (f"k1:{REAL_KEY_B64}, :{REAL_KEY_B64}", False),
    (f"ck1:{base64.b64encode(b'0' * 32).decode()}", False),
    (f"ck1:{base64.b64encode(hashlib.sha256(JWT_SECRET.encode()).digest()).decode()}", False),
    (f"derived-{hashlib.sha256(JWT_SECRET.encode()).hexdigest()[:8]} :"
     f"{base64.b64encode(hashlib.sha256(JWT_SECRET.encode()).digest()).decode()}", False),
    (f"dev :{base64.b64encode(b'0' * 32).decode()}, k1 :{REAL_KEY_B64}", True),
    (f"derived-{hashlib.sha256(JWT_SECRET.encode()).hexdigest()[:8]} :"
     f"{base64.b64encode(hashlib.sha256(JWT_SECRET.encode()).digest()).decode()}, "
     f"k1 :{REAL_KEY_B64}", True),
    (f"ck1:{REAL_KEY_B64}", True),
])
def test_startup_gate_enforces_kid_and_material_rules(monkeypatch, credential_keys, ok):
    """启动门禁：空/非法 kid、非法项、dev 公钥/派生材料复用都拒绝；strip 后合法组合放行。"""
    monkeypatch.setattr(sc, "_load", lambda: {"credential_keys": credential_keys})
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    msg = sc.credential_keys_startup_error()
    if ok:
        assert msg == "", msg
    else:
        assert msg, f"应拒绝：{credential_keys}"


def test_startup_gate_rejects_env_jwt_secret_base64_reuse(monkeypatch):
    """JWT_SECRET 本身是 base64 编码密钥（44 字符）时，解出的 32 字节也不得复用。"""
    secret_b64 = base64.b64encode(b"t" * 32).decode()
    key = base64.b64decode(secret_b64)
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"ck1:{base64.b64encode(key).decode()}"})
    monkeypatch.setenv("JWT_SECRET", secret_b64)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    msg = sc.credential_keys_startup_error()
    assert msg and "base64" in msg, msg


def test_runtime_signing_rejects_env_jwt_secret_base64_reuse(monkeypatch):
    secret_b64 = base64.b64encode(b"t" * 32).decode()
    key = base64.b64decode(secret_b64)
    monkeypatch.setenv("JWT_SECRET", secret_b64)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"ck1:{base64.b64encode(key).decode()}"})
    with pytest.raises(cc.KeyringConfigError, match="base64"):
        cc.encrypt("secret-value")


@pytest.mark.parametrize("case", [
    "dev-public", "sha256-jwt", "raw-jwt",
    "jwt-pool-raw", "jwt-pool-b64", "jwt-pool-sha256", "jwt-pool-hkdf",
])
def test_runtime_signing_rejects_reused_or_dev_key_material(monkeypatch, case):
    """运行时独立签发候选不得复用 JWT 侧材料或内置 dev 公钥（不静默回退 dev/derived）。"""
    secret = "s" * 32
    pool_secret = "p" * 40
    pool_b64 = base64.b64encode(b"q" * 32).decode()
    extra: dict = {}
    if case == "dev-public":
        key = b"0" * 32
    elif case == "sha256-jwt":
        key = hashlib.sha256(secret.encode()).digest()
    elif case == "raw-jwt":
        key = secret.encode()
    elif case == "jwt-pool-raw":
        key = b"r" * 32
        extra = {"jwt": {"secret_keys": f"j1:{'r' * 32}"}}
    elif case == "jwt-pool-b64":
        key = base64.b64decode(pool_b64)
        extra = {"jwt": {"secret_keys": f"j1:{pool_b64}"}}
    elif case == "jwt-pool-sha256":
        key = hashlib.sha256(pool_secret.encode()).digest()
        extra = {"jwt": {"secret_keys": f"j1:{pool_secret}"}}
    else:
        key = sc.credential_key_from_jwt_secret(pool_secret)
        extra = {"jwt": {"secret_keys": f"j1:{pool_secret}"}}
    monkeypatch.setenv("JWT_SECRET", secret)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"ck1:{base64.b64encode(key).decode()}", **extra})
    with pytest.raises(cc.KeyringConfigError):
        cc.encrypt("secret-value")


def test_runtime_signing_rejects_dev_public_without_prod_criteria(monkeypatch):
    """材料独立性不依赖生产判据：worker 无 prod 标记时也不得用 dev 公钥签发。"""
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"ck1:{base64.b64encode(b'0' * 32).decode()}"})
    with pytest.raises(cc.KeyringConfigError):
        cc.encrypt("secret-value")


def test_runtime_signing_accepts_random_independent_key(monkeypatch):
    import secrets as _secrets
    key = _secrets.token_bytes(32)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"ck1:{base64.b64encode(key).decode()}"})
    sealed = cc.encrypt("secret-value")
    assert sealed.startswith("ck1:") and cc.decrypt(sealed) == "secret-value"


@pytest.mark.parametrize("case", ["dev", "derived"])
def test_runtime_strips_kid_before_family_recognition(monkeypatch, case):
    """``"dev :<公钥>"`` / ``"derived-<hash> :<派生密钥>"`` 不得被当作独立 kid 选中。"""
    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    if case == "dev":
        family_kid, family_key = "dev", b"0" * 32
    else:
        family_kid, family_key = "derived-" + legacy.hex()[:8], legacy
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys":
            f" {family_kid} :{base64.b64encode(family_key).decode()}, k1 :{REAL_KEY_B64}"})
    sealed = cc.encrypt("secret-value")
    assert sealed.startswith("k1:"), sealed
    assert cc.decrypt(sealed) == "secret-value"


@pytest.mark.parametrize("case", ["dev", "derived"])
def test_runtime_rejects_disguised_legacy_family_without_allow_switch(monkeypatch, case):
    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    if case == "dev":
        kid, key = "dev", b"0" * 32
    else:
        kid, key = "derived-" + legacy.hex()[:8], legacy
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"{kid} :{base64.b64encode(key).decode()}"})
    with pytest.raises(cc.KeyringConfigError):
        cc.encrypt("secret-value")


@pytest.mark.parametrize("entry", [f":{REAL_KEY_B64}", f" :{REAL_KEY_B64}"])
def test_runtime_rejects_empty_kid_ring(monkeypatch, entry):
    monkeypatch.setattr(sc, "_load", lambda: {"credential_keys": entry})
    res = cc.audit_keyring()
    assert res["kids"] == [] and any("empty-kid" in x for x in res["invalid"]), res
    with pytest.raises(RuntimeError):
        cc.encrypt("secret-value")


@pytest.mark.parametrize("prod", [False, True])
def test_runtime_rejects_ring_with_invalid_item_even_with_independent_key(monkeypatch, prod):
    """与启动门禁一致：环内另有合法独立 kid 时，存在非法项仍拒绝签发（不依赖生产判据）。"""
    if prod:
        monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"k1:{REAL_KEY_B64}, :{REAL_KEY_B64}"})
    with pytest.raises(cc.KeyringConfigError, match="empty-kid"):
        cc.encrypt("secret-value")


def test_signing_helpers_reject_reused_material(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")
    key = hashlib.sha256(JWT_SECRET.encode()).digest()
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"ck1:{base64.b64encode(key).decode()}"})
    with pytest.raises(cc.KeyringConfigError):
        cc._get_current_key()
    with pytest.raises(cc.KeyringConfigError):
        cc._ensure_signable_key()


# ---------- ② 历史 kid 只读兼容 ----------

def test_legacy_derived_kid_still_resolves(monkeypatch):
    """derived-<8hex>（sha256 单轮）按当前 JWT_SECRET 归位。"""
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    assert sc.derived_credential_key_for_kid("derived-" + legacy.hex()[:8]) == legacy
    assert sc.derived_credential_key_for_kid("derived") == legacy
    assert sc.derived_credential_key_for_kid("derived-deadbeef") is None
    assert sc.derived_credential_key_for_kid("k-other") is None


def test_hkdf_kid_resolves_to_hkdf_key(monkeypatch):
    monkeypatch.setattr(sc, "_load", lambda: {})
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    key = sc.credential_key_from_jwt_secret(JWT_SECRET)
    assert sc.derived_credential_key_for_kid("hkdf2-" + key.hex()[:8]) == key


def test_crypto_decrypts_legacy_envelope_with_only_explicit_key_in_ring(monkeypatch):
    """密钥环只有独立 k1 时，仍能解开历史 derived 信封（只读兼容）。"""
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    import secrets as _secrets

    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    nonce, ct = _secrets.token_bytes(12), None
    ct = AESGCM(legacy).encrypt(nonce, b"bot-token-legacy", None)
    env = f"derived-{legacy.hex()[:8]}:{base64.b64encode(nonce).decode()}:" \
          f"{base64.b64encode(ct).decode()}"

    _explicit_key(monkeypatch)
    assert cc.decrypt(env) == "bot-token-legacy"


def test_crypto_still_raises_unknown_key_for_foreign_kid(monkeypatch):
    _explicit_key(monkeypatch)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    with pytest.raises(cc.UnknownKeyError):
        cc.decrypt("k-other:AAAAAAAAAAAAAAAA:AAAAAAAAAAAAAAAAAAAAAA==")


# ---------- ③ 迁移脚本（sqlite 上跑真实逻辑） ----------

def _seed_sqlite():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE user_credentials (id INTEGER PRIMARY KEY, config_json TEXT)")
    conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, env_extra TEXT)")
    conn.execute("CREATE TABLE untouched (id INTEGER PRIMARY KEY, note TEXT)")

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    import secrets as _secrets

    def seal(key: bytes, kid: str, plain: str) -> str:
        nonce = _secrets.token_bytes(12)
        ct = AESGCM(key).encrypt(nonce, plain.encode(), None)
        return f"{kid}:{base64.b64encode(nonce).decode()}:{base64.b64encode(ct).decode()}"

    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    dev_key = b"0" * 32
    conn.execute("INSERT INTO user_credentials (id, config_json) VALUES (1, ?)",
                 (seal(legacy, "derived-" + legacy.hex()[:8], '{"pat":"p1"}'),))
    conn.execute("INSERT INTO user_credentials (id, config_json) VALUES (2, ?)",
                 (seal(dev_key, "dev", '{"pat":"p2"}'),))
    conn.execute("INSERT INTO agent_tasks (id, env_extra) VALUES ('t1', ?)",
                 ("enc:v1:" + seal(legacy, "derived", "{}"),))
    conn.execute("INSERT INTO untouched (id, note) VALUES (1, 'a:b:c')")
    conn.commit()
    return conn


def _migration_module():
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parents[2] / \
        "scripts/migrations/011_rewrap_derived_credential_envelopes.py"
    spec = importlib.util.spec_from_file_location("mig011", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_migration(monkeypatch, conn, *argv):
    mod = _migration_module()
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", conn)
    monkeypatch.setenv("DEVOPS_DB_PATH", "sqlite::memory:")
    monkeypatch.delenv("DEVOPS_DB_BACKEND", raising=False)
    return mod.main(list(argv))


def _hide_cryptography(monkeypatch):
    """模拟 cryptography 未安装：仅置 sys.modules['cryptography']=None 挡不住已加载的子模块。"""
    import builtins

    real_import = builtins.__import__

    def _fake_import(name, *args, **kwargs):
        if name == "cryptography" or name.startswith("cryptography."):
            raise ModuleNotFoundError("No module named 'cryptography'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fake_import)


def _seed_sqlite_undecodable(*, with_ready: bool = False):
    """用另一份密钥封的 derived 信封：迁移解不开，只能保留并重配凭据。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE user_credentials (id INTEGER PRIMARY KEY, config_json TEXT)")
    conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, env_extra TEXT)")
    if with_ready:
        legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
        conn.execute("INSERT INTO user_credentials (id, config_json) VALUES (1, ?)",
                     (_seal_with(legacy, "derived-" + legacy.hex()[:8], '{"pat":"p1"}'),))
    foreign = b"f" * 32
    env = "enc:v1:" + _seal_with(foreign, "derived-" + foreign.hex()[:8], "{}")
    conn.execute("INSERT INTO agent_tasks (id, env_extra) VALUES ('t-bad', ?)", (env,))
    conn.commit()
    return conn


def test_migration_dry_run_then_apply_then_idempotent(monkeypatch, capsys):
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    _explicit_key(monkeypatch)
    conn = _seed_sqlite()

    assert _run_migration(monkeypatch, conn, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "可重封 3" in out, out
    # dry-run 未改数据
    assert conn.execute("SELECT config_json FROM user_credentials WHERE id=1").fetchone()[0] \
        .startswith("derived-")

    assert _run_migration(monkeypatch, conn, "--apply") == 0
    out = capsys.readouterr().out
    assert "自检通过" in out, out

    rows = conn.execute("SELECT config_json FROM user_credentials").fetchall()
    assert all(r[0].startswith("k1:") for r in rows), rows
    enc = conn.execute("SELECT env_extra FROM agent_tasks").fetchone()[0]
    assert enc.startswith("enc:v1:k1:")
    # 明文内容不丢
    assert cc.decrypt(rows[0][0]) == '{"pat":"p1"}'
    assert cc.decrypt(enc[len("enc:v1:"):]) == "{}"

    # 幂等：再跑一遍 0 条可迁
    assert _run_migration(monkeypatch, conn, "--apply") == 0
    out = capsys.readouterr().out
    assert "无需变更" in out, out


def test_migration_refuses_when_signing_key_is_derived(monkeypatch, capsys):
    """密钥环仍是派生密钥时拒绝迁移（否则只是把密文搬到另一枚弱密钥）。"""
    _no_credential_keys(monkeypatch)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    conn = _seed_sqlite()
    assert _run_migration(monkeypatch, conn, "--apply") == 2
    err = capsys.readouterr().err
    assert "拒绝执行" in err

# ---------- ③b R-01：011 目标密钥材料校验 ----------

@pytest.mark.parametrize("case", [
    "dev-public", "sha256-jwt", "raw-jwt", "env-jwt-b64", "jwt-pool-b64",
])
def test_migration_refuses_target_key_material_reuse(monkeypatch, capsys, case):
    """011 目标密钥换成独立 kid 名但复用 JWT/dev 材料 → exit 2 且不改数据。"""
    secret = "s" * 32
    pool_b64 = base64.b64encode(b"q" * 32).decode()
    if case == "dev-public":
        key, extra = b"0" * 32, {}
    elif case == "sha256-jwt":
        key, extra = hashlib.sha256(secret.encode()).digest(), {}
    elif case == "raw-jwt":
        key, extra = secret.encode(), {}
    elif case == "env-jwt-b64":
        secret = base64.b64encode(b"t" * 32).decode()
        key, extra = base64.b64decode(secret), {}
    else:
        key, extra = base64.b64decode(pool_b64), {"jwt": {"secret_keys": f"j1:{pool_b64}"}}
    monkeypatch.setenv("JWT_SECRET", secret)
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"ck1:{base64.b64encode(key).decode()}", **extra})
    conn = _seed_sqlite()
    before = conn.execute("SELECT config_json FROM user_credentials WHERE id=1").fetchone()[0]

    rc = _run_migration(monkeypatch, conn, "--apply")
    out, err = capsys.readouterr()

    assert rc == 2, (out, err)
    assert "目标签发 kid=ck1" not in out and "（独立密钥）" not in out, out
    assert ("拒绝" in err or "不独立" in err or "材料" in err), err
    after = conn.execute("SELECT config_json FROM user_credentials WHERE id=1").fetchone()[0]
    assert after == before, "拒绝时不得改写任何凭据行"
    assert conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE name LIKE 'grape_t_rewrap_011_bak_%'"
    ).fetchone()[0] == 0, "拒绝时不得进入备份/改写阶段"


def test_target_kid_calls_public_material_validator(monkeypatch):
    """_target_kid 必须显式调用公开材料校验（即使 _get_current_key 被替换）。"""
    mod = _migration_module()
    monkeypatch.setattr(cc, "_get_current_key", lambda: ("ck1", b"k" * 32))
    monkeypatch.setattr(sc, "credential_key_material_error_for",
                        lambda kid, key: f"材料不独立(kid={kid})")
    with pytest.raises(RuntimeError, match="材料不独立"):
        mod._target_kid()


def test_target_kid_accepts_random_independent_key(monkeypatch):
    import secrets as _secrets
    key = _secrets.token_bytes(32)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"ck1:{base64.b64encode(key).decode()}"})
    mod = _migration_module()
    assert mod._target_kid() == "ck1"


@pytest.mark.parametrize("raw", [
    f":{REAL_KEY_B64}",
    f" :{REAL_KEY_B64}",
    f"de v:{REAL_KEY_B64}",
    f"k1:{REAL_KEY_B64}, :{REAL_KEY_B64}",
])
def test_migration_refuses_invalid_kid_ring(monkeypatch, capsys, raw):
    """R-06/011 对齐：空/空白/非法 kid 与非法项整环拒绝，不跳过后续跑迁移。"""
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setattr(sc, "_load", lambda: {"credential_keys": raw})
    conn = _seed_sqlite()
    before = conn.execute("SELECT config_json FROM user_credentials WHERE id=1").fetchone()[0]

    rc = _run_migration(monkeypatch, conn, "--apply")
    out, err = capsys.readouterr()

    assert rc == 2, (out, err)
    assert "目标签发" not in out and "（独立密钥）" not in out, out
    assert any(tok in err for tok in ("非法", "拒绝", "empty-kid", "bad-kid")), err
    assert conn.execute("SELECT config_json FROM user_credentials WHERE id=1").fetchone()[0] == before


# ---------- ④ 迁移脚本：JSON 内嵌信封（oauth_states.data_json） ----------

def _seal_with(key: bytes, kid: str, plain: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    import secrets as _secrets

    nonce = _secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(nonce, plain.encode(), None)
    return (f"{kid}:{base64.b64encode(nonce).decode()}:"
            f"{base64.b64encode(ct).decode()}")


def _seed_sqlite_json(payload: dict) -> sqlite3.Connection:
    """只有 oauth_states 的库：信封嵌在 data_json 的字符串叶子上。"""
    import json
    import time as _time

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE oauth_states (state TEXT PRIMARY KEY, provider TEXT, "
                 "data_json TEXT, expires REAL)")
    conn.execute("INSERT INTO oauth_states (state, provider, data_json, expires) "
                 "VALUES ('s1', 'gitcode', ?, ?)",
                 (json.dumps(payload), _time.time() + 600))
    conn.commit()
    return conn


def test_migration_rewraps_json_embedded_envelope(monkeypatch, capsys):
    """dry-run 必须把 JSON 内嵌信封计入命中；apply 只改叶子、不动其它字段。"""
    import json

    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    _explicit_key(monkeypatch)
    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    conn = _seed_sqlite_json({
        "oauth_access_token_enc": _seal_with(legacy, "derived-" + legacy.hex()[:8], "tok-1"),
        "provider": "gitcode",
        "count": 3,
    })

    assert _run_migration(monkeypatch, conn, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "oauth_states.data_json(json)" in out, out
    assert "命中派生/dev 信封 1 个；可重封 1 个（涉及 1 处值）" in out, out
    assert conn.execute("SELECT data_json FROM oauth_states").fetchone()[0].find("derived-") > 0

    assert _run_migration(monkeypatch, conn, "--apply") == 0
    capsys.readouterr()
    raw = conn.execute("SELECT data_json FROM oauth_states").fetchone()[0]
    data = json.loads(raw)
    assert data["oauth_access_token_enc"].startswith("k1:"), data
    assert data["provider"] == "gitcode" and data["count"] == 3, data
    assert cc.decrypt(data["oauth_access_token_enc"]) == "tok-1"

    # 幂等：同一行再次 dry-run 不再命中
    assert _run_migration(monkeypatch, conn, "--dry-run") == 0
    assert "命中派生/dev 信封 0 个" in capsys.readouterr().out


def test_migration_counts_multiple_envelopes_inside_one_json(monkeypatch, capsys):
    """一行 JSON 里两个信封：计数按信封算（2），apply 时整行一次 UPDATE。"""
    import json

    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    _explicit_key(monkeypatch)
    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    kid = "derived-" + legacy.hex()[:8]
    conn = _seed_sqlite_json({"a_enc": _seal_with(legacy, kid, "a"),
                              "b_enc": _seal_with(legacy, kid, "b")})

    assert _run_migration(monkeypatch, conn, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "命中派生/dev 信封 2 个；可重封 2 个（涉及 1 处值）" in out, out
    assert _run_migration(monkeypatch, conn, "--apply") == 0
    capsys.readouterr()
    data = json.loads(conn.execute("SELECT data_json FROM oauth_states").fetchone()[0])
    assert cc.decrypt(data["a_enc"]) == "a" and cc.decrypt(data["b_enc"]) == "b"


def test_migration_reports_json_undecodable_leaf(monkeypatch, capsys):
    """JSON 里用另一份 JWT_SECRET 封的信封：计入 undecodable，不改该叶子。"""
    import json
    import secrets as _secrets

    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    _explicit_key(monkeypatch)
    foreign = _secrets.token_bytes(32)
    conn = _seed_sqlite_json({"oauth_access_token_enc":
                              _seal_with(foreign, "derived-" + foreign.hex()[:8], "x")})

    assert _run_migration(monkeypatch, conn, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "命中派生/dev 信封 1 个；可重封 0 个（涉及 0 处值）；解不开 1" in out, out
    raw = conn.execute("SELECT data_json FROM oauth_states").fetchone()[0]
    assert "derived-" in json.loads(raw)["oauth_access_token_enc"]


def test_migration_ignores_non_json_values(monkeypatch, capsys):
    """列里不是 JSON（含冒号的普通文本）→ 跳过且不报错。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE oauth_states (state TEXT PRIMARY KEY, provider TEXT, "
                 "data_json TEXT, expires REAL)")
    conn.execute("INSERT INTO oauth_states VALUES ('s1','gitcode','not-json:a:b',1)")
    conn.commit()
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    _explicit_key(monkeypatch)
    assert _run_migration(monkeypatch, conn, "--dry-run") == 0
    assert "命中派生/dev 信封 0 个" in capsys.readouterr().out


# ---------- ③b 迁移脚本：残留退出码 / 依赖预检 / 方言与元数据异常 ----------

@pytest.mark.parametrize("accept", [False, True])
def test_migration_apply_undecodable_only_is_not_success(monkeypatch, capsys, accept):
    """--apply 无可迁移项但有不可解残留：不得只说「无需变更」，默认非 0。"""
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    _explicit_key(monkeypatch)
    conn = _seed_sqlite_undecodable()

    assert _run_migration(monkeypatch, conn, "--dry-run") == 0
    dry = capsys.readouterr().out
    assert "解不开 1" in dry and "dry-run 结束" in dry, dry

    argv = ["--apply"] + (["--accept-undecodable"] if accept else [])
    assert _run_migration(monkeypatch, conn, *argv) == (0 if accept else 3)
    out = capsys.readouterr().out
    assert "无需迁移" in out and "不可解残留 1" in out and "残留不可解 1" in out, out
    assert "无需变更" not in out and "自检通过" not in out, out


@pytest.mark.parametrize("accept", [False, True])
def test_migration_apply_with_undecodable_residue_reports_residue(monkeypatch, capsys, accept):
    """迁移成功但仍有不可解残留：输出「已迁移 / 残留不可解」，默认 exit 3。"""
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    _explicit_key(monkeypatch)
    conn = _seed_sqlite_undecodable(with_ready=True)

    argv = ["--apply"] + (["--accept-undecodable"] if accept else [])
    assert _run_migration(monkeypatch, conn, *argv) == (0 if accept else 3)
    out = capsys.readouterr().out
    assert "已迁移 1 条" in out and "残留不可解 1 个" in out, out
    assert "自检通过" not in out and "无未迁移" not in out, out
    assert conn.execute("SELECT config_json FROM user_credentials").fetchone()[0].startswith("k1:")
    bad = conn.execute("SELECT env_extra FROM agent_tasks WHERE id='t-bad'").fetchone()[0]
    assert bad.startswith("enc:v1:derived-"), bad


def test_migration_existing_propagates_mysql_metadata_error(monkeypatch):
    """MySQL 方言下 information_schema 查询异常必须上抛，不得降级为「表不存在」。"""
    mod = _migration_module()
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")

    class _BoomCursor:
        def execute(self, sql, params=None):
            if sql.strip().upper() == "SELECT DATABASE()":
                return
            raise RuntimeError("SELECT command denied for information_schema")

        def fetchone(self):
            return ("sample_prod_db",)

        def fetchall(self):
            return []

    class _Conn:
        def cursor(self):
            return _BoomCursor()

    with pytest.raises(RuntimeError, match="denied"):
        mod._existing(_Conn(), "user_credentials", ["config_json"])


def test_migration_mysql_without_current_database_fails_loudly(monkeypatch):
    """连接未选库时 information_schema 必然查不到表：显式报错，不静默跳过。"""
    mod = _migration_module()
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")

    class _Cursor:
        def execute(self, sql, params=None):
            return None

        def fetchone(self):
            return (None,)

        def fetchall(self):
            return []

    class _Conn:
        def cursor(self):
            return _Cursor()

    with pytest.raises(RuntimeError, match="DATABASE"):
        mod._existing(_Conn(), "user_credentials", ["config_json"])


def test_migration_existing_treats_missing_sqlite_table_as_absent(monkeypatch):
    """SQLite 缺表是正常「不存在」：PRAGMA 返回空集，不当作错误。"""
    mod = _migration_module()
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    conn = sqlite3.connect(":memory:")

    assert mod._existing(conn, "missing_table", ["config_json"]) == []
    conn.execute("CREATE TABLE user_credentials (id INTEGER, config_json TEXT)")
    assert mod._existing(conn, "user_credentials", ["config_json", "nope"]) == ["config_json"]


def test_migration_placeholder_prefers_backend_env(monkeypatch):
    """方言按 DEVOPS_DB_BACKEND 判定，不靠异常探测。"""
    mod = _migration_module()
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
    assert mod._ph(None) == "%s"
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    assert mod._ph(None) == "?"


def test_migration_preflight_reports_missing_cryptography(monkeypatch):
    """缺 cryptography 时预检返回明确错误，不进入扫描。"""
    mod = _migration_module()
    _hide_cryptography(monkeypatch)
    msg = mod._preflight()
    assert "cryptography" in msg, msg


def test_migration_plan_propagates_missing_cryptography(monkeypatch):
    """_plan 遇到 ImportError/ModuleNotFoundError 必须上抛，不得计成 undecodable。"""
    mod = _migration_module()
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, env_extra TEXT)")
    conn.execute("INSERT INTO agent_tasks (id, env_extra) VALUES ('t1', ?)",
                 ("enc:v1:derived:AAAA:BBBB",))
    conn.commit()
    _hide_cryptography(monkeypatch)
    with pytest.raises(ModuleNotFoundError):
        mod._plan(conn)


def test_migration_main_preflight_rejects_missing_cryptography(monkeypatch, capsys):
    """main() 在任何 DB 访问前预检依赖：缺 cryptography → 明确报错 + exit 2。"""
    mod = _migration_module()
    _hide_cryptography(monkeypatch)
    assert mod.main(["--apply"]) == 2
    err = capsys.readouterr().err
    assert "依赖预检失败" in err and "cryptography" in err, err


# ---------- ⑤ 迁移/兼容读的环境口径与启动门禁 ----------

def test_derived_key_for_kid_warns_when_env_secret_missing(monkeypatch, caplog):
    """security.json 有密钥池、env 无 JWT_SECRET → 返回 None 并明确提示（不误导成换过密钥）。"""
    monkeypatch.setattr(sc, "_load", lambda: {"jwt": {"secret_keys": "k1:abc"}})
    monkeypatch.setattr(sc, "_env_secret_warned", False)
    monkeypatch.delenv("JWT_SECRET", raising=False)
    with caplog.at_level("WARNING"):
        assert sc.derived_credential_key_for_kid("derived-deadbeef") is None
    messages = [r.getMessage() for r in caplog.records]
    assert any("JWT_SECRET" in m and "jwt.secret_keys" in m for m in messages), messages


def test_startup_gate_aggregates_credential_key_error(monkeypatch):
    """生产门禁：派生被拒的 RuntimeError 要收进 errors 聚合，而不是裸 traceback。"""
    import src.api.main as main_mod
    from src.domains.mgmt.auth import providers as prov
    from src.api import db_setup as dbs
    from src.kernel.auth_sdk import jwt_utils

    monkeypatch.setattr(sc, "is_production", lambda: True)
    monkeypatch.setattr(sc, "get_jwt_kid_current", lambda: "k1")
    monkeypatch.setattr(sc, "get_jwt_secret_keys", lambda: "k1:abc")
    monkeypatch.setattr(sc, "get_credential_keys",
                        lambda: (_ for _ in ()).throw(
                            RuntimeError("凭据密钥不得由 JWT_SECRET 派生（生产判据命中；"
                                         "请配置 credential_keys）")))
    monkeypatch.setattr(jwt_utils, "validate_jwt_secret", lambda: True)
    monkeypatch.setattr(prov, "list_providers", lambda: [])
    monkeypatch.setattr(prov, "get_provider", lambda p: {})
    monkeypatch.setattr(dbs, "append_default_admin_password_error", lambda errors: None)

    with pytest.raises(SystemExit) as ei:
        main_mod._startup_security_check()
    msg = str(ei.value)
    assert "凭据加密密钥不可用" in msg and "credential_keys" in msg, msg
