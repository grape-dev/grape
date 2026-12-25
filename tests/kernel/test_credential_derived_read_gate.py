"""评审修复 5：历史 derived 只读回退的显式禁用开关。

默认关闭保留迁移/回滚窗口；开启后环内未命中不再按 JWT_SECRET 派生解密，
环内显式 kid（含 derived 家族名）仍按环内密钥解。
"""
from __future__ import annotations

import base64
import hashlib
import logging

import pytest

from src.kernel import security_config as sc
import src.domains.mgmt.auth.credential_crypto as cc

SWITCH_ENV = "GRAPE_FORBID_DERIVED_CREDENTIAL_READ"
JWT_SECRET = "j" * 64
RING_KEY = b"k" * 32


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    for name in ("GRAPE_DSN_RUNTIME", "GRAPE_DSN_MGMT", "GRAPE_DSN_INSIGHT",
                 "DEVOPS_DB_URL", "DEVOPS_DB_NAME", "GRAPE_RUNTIME_DB_NAME",
                 "DEVOPS_DB_HOST", "DEVOPS_DB_PATH", "DEVOPS_DB_BACKEND",
                 "GRAPE_HOST_ENV", "GRAPE_ALLOW_DEV_ENVELOPE",
                 "GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY", "JWT_SECRET",
                 "ADMIN_JWT_SECRET", SWITCH_ENV):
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


def _ring(monkeypatch, *pairs):
    raw = ",".join(f"{kid}:{base64.b64encode(key).decode()}" for kid, key in pairs)
    monkeypatch.setattr(sc, "_load", lambda: {"credential_keys": raw})


def _seal(key, kid, plain):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    import secrets

    nonce = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(nonce, plain.encode(), None)
    return f"{kid}:{base64.b64encode(nonce).decode()}:{base64.b64encode(ct).decode()}"


def _legacy_key():
    return hashlib.sha256(JWT_SECRET.encode()).digest()


# ---------- 开关真值解析 ----------

@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on", " On "])
def test_switch_truthy_values_enable_gate(monkeypatch, raw):
    monkeypatch.setenv(SWITCH_ENV, raw)
    assert cc.forbid_derived_credential_read() is True


@pytest.mark.parametrize("raw", ["", "0", "false", "no", "off", "enabled"])
def test_switch_falsy_values_leave_gate_off(monkeypatch, raw):
    monkeypatch.setenv(SWITCH_ENV, raw)
    assert cc.forbid_derived_credential_read() is False


def test_switch_defaults_off(monkeypatch):
    assert cc.forbid_derived_credential_read() is False


# ---------- 默认/关闭：保留 derived 回退（迁移与回滚窗口） ----------

@pytest.mark.parametrize("raw", [None, "0", "false", "off"])
def test_derived_fallback_readable_when_switch_off(monkeypatch, raw):
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    if raw is not None:
        monkeypatch.setenv(SWITCH_ENV, raw)
    legacy = _legacy_key()
    kid = "derived-" + legacy.hex()[:8]
    _ring(monkeypatch, ("k1", RING_KEY))
    assert cc.decrypt(_seal(legacy, kid, "legacy-token")) == "legacy-token"


# ---------- 开启：derived 家族回退全部被拦 ----------

@pytest.mark.parametrize("kind", ["derived", "derived-sha256", "hkdf2"])
def test_switch_on_blocks_derived_fallback(monkeypatch, kind):
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv(SWITCH_ENV, "1")
    _ring(monkeypatch, ("k1", RING_KEY))
    if kind == "hkdf2":
        key = sc.credential_key_from_jwt_secret(JWT_SECRET)
        kid = "hkdf2-" + key.hex()[:8]
    else:
        key = _legacy_key()
        kid = "derived" if kind == "derived" else "derived-" + key.hex()[:8]
    env = _seal(key, kid, "legacy-token")

    assert cc._get_key_by_id(kid) is None
    with pytest.raises(cc.UnknownKeyError) as ei:
        cc.decrypt(env)
    assert ei.value.kid == kid


# ---------- 环内命中不受开关影响（含显式配置的 derived 家族 kid） ----------

@pytest.mark.parametrize("case", ["independent", "derived-bare", "derived-sha256", "hkdf2"])
def test_switch_on_keeps_ring_hits(monkeypatch, case):
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv(SWITCH_ENV, "1")
    ring_key = b"r" * 32
    if case == "independent":
        kid = "k1"
    elif case == "derived-bare":
        kid = "derived"
    elif case == "derived-sha256":
        kid = "derived-" + ring_key.hex()[:8]
    else:
        kid = "hkdf2-" + ring_key.hex()[:8]
    _ring(monkeypatch, (kid, ring_key))
    env = _seal(ring_key, kid, "ring-token")

    assert cc._get_key_by_id(kid) == ring_key
    assert cc.decrypt(env) == "ring-token"


# ---------- 告警一次且不含敏感值 ----------

def test_switch_on_warns_once_without_secret_material(monkeypatch, caplog):
    secret = "JWT-SECRET-DO-NOT-LEAK-0123456789abcdef"
    monkeypatch.setenv("JWT_SECRET", secret)
    monkeypatch.setenv(SWITCH_ENV, "1")
    legacy = hashlib.sha256(secret.encode()).digest()
    kid = "derived-" + legacy.hex()[:8]
    _ring(monkeypatch, ("k1", RING_KEY))
    env = _seal(legacy, kid, "legacy-token")

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            with pytest.raises(cc.UnknownKeyError):
                cc.decrypt(env)
        assert cc._get_key_by_id(kid) is None

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    hits = [m for m in warnings if SWITCH_ENV in m]
    assert len(hits) == 1, warnings
    assert kid in hits[0]
    assert not any("011_rewrap_derived_credential_envelopes.py" in m for m in warnings), warnings
    joined = "\n".join(warnings)
    assert secret not in joined
    assert legacy.hex() not in joined
    assert base64.b64encode(legacy).decode() not in joined
    assert base64.b64encode(RING_KEY).decode() not in joined


# ---------- 开关逐次读取：关闭后回退立即恢复 ----------

def test_switch_reads_env_per_call_and_rollback_restores_fallback(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    legacy = _legacy_key()
    kid = "derived-" + legacy.hex()[:8]
    _ring(monkeypatch, ("k1", RING_KEY))
    env = _seal(legacy, kid, "legacy-token")

    monkeypatch.setenv(SWITCH_ENV, "1")
    with pytest.raises(cc.UnknownKeyError):
        cc.decrypt(env)

    monkeypatch.delenv(SWITCH_ENV)
    assert cc.decrypt(env) == "legacy-token"
