from __future__ import annotations

import base64
import sys

import pytest

from src.kernel import security_config as sc
import src.domains.mgmt.auth.credential_crypto as cc

REAL_KEY_B64 = base64.b64encode(b"k" * 32).decode()


def _reset_ring(monkeypatch):
    monkeypatch.setattr(cc, "_loaded", False)
    monkeypatch.setattr(cc, "_current_key_id", "")
    monkeypatch.setattr(cc, "_keys", {})


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("GRAPE_DSN_RUNTIME", "GRAPE_DSN_MGMT", "GRAPE_DSN_INSIGHT",
                 "DEVOPS_DB_NAME", "GRAPE_RUNTIME_DB_NAME", "DEVOPS_DB_HOST",
                 "DEVOPS_DB_PATH", "GRAPE_HOSTNAME", "GRAPE_HOST_ENV",
                 "GRAPE_ALLOW_DEV_ENVELOPE", "JWT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sc, "_config", None)
    _reset_ring(monkeypatch)
    yield
    _reset_ring(monkeypatch)


def _prod_dsn(monkeypatch):
    monkeypatch.setenv("DEVOPS_DB_NAME", "grape_prod_runtime")



def test_forbidden_reasons_collect_all_three_criteria(monkeypatch):
    monkeypatch.setattr(sc, "_load", lambda: {"env": "production"})
    monkeypatch.setenv("GRAPE_DSN_RUNTIME", "mysql://u:***@127.0.0.1:3306/grape_prod_runtime")
    monkeypatch.setenv("GRAPE_HOSTNAME", "prod-master-001")

    reasons = sc.dev_envelope_forbidden_reasons()

    assert any("env=production" in r for r in reasons)
    assert any("GRAPE_DSN_RUNTIME" in r for r in reasons)
    assert any("host=" in r for r in reasons)
    assert sc.forbid_dev_envelope_reason() == "; ".join(reasons)


def test_prod_markers_do_not_hit_product_like_names(monkeypatch):
    monkeypatch.setattr(sc, "_load", lambda: {})
    monkeypatch.setenv("DEVOPS_DB_NAME", "grape_productbox")
    monkeypatch.setenv("DEVOPS_DB_HOST", "reproduction-db")
    monkeypatch.setenv("DEVOPS_DB_PATH", "data/grape_dev_runtime.db")
    monkeypatch.setenv("GRAPE_HOSTNAME", "devbox-001")

    assert sc.dev_envelope_forbidden_reasons() == []
    assert sc.forbid_dev_envelope_reason() == ""


def test_prod_host_env_marker_triggers_forbid(monkeypatch):
    monkeypatch.setattr(sc, "_load", lambda: {})
    monkeypatch.setenv("GRAPE_HOST_ENV", "production")

    assert any("GRAPE_HOST_ENV" in r for r in sc.dev_envelope_forbidden_reasons())


def test_allow_switch_is_explicit_and_default_off(monkeypatch):
    _prod_dsn(monkeypatch)
    monkeypatch.setattr(sc, "_load", lambda: {})
    assert sc.allow_dev_envelope() is False
    assert sc.forbid_dev_envelope_reason()

    monkeypatch.setenv("GRAPE_ALLOW_DEV_ENVELOPE", "1")
    assert sc.allow_dev_envelope() is True
    assert sc.forbid_dev_envelope_reason() == ""



def test_get_credential_keys_refuses_dev_fallback_on_prod_dsn(monkeypatch):
    _prod_dsn(monkeypatch)
    monkeypatch.setattr(sc, "_load", lambda: {})

    with pytest.raises(RuntimeError, match="dev 密钥"):
        sc.get_credential_keys()


def test_get_credential_keys_still_falls_back_in_dev(monkeypatch):
    monkeypatch.setattr(sc, "_load", lambda: {})

    keys = sc.get_credential_keys()

    assert keys.startswith("dev:")
    assert keys.split(":", 1)[1] == base64.b64encode(b"0" * 32).decode()



def test_encrypt_refuses_dev_only_ring_in_forbidden_state(monkeypatch):
    _prod_dsn(monkeypatch)
    monkeypatch.setattr(sc, "_load",
                        lambda: {"credential_keys": "dev:" + base64.b64encode(b"0" * 32).decode()})

    with pytest.raises(RuntimeError, match="dev"):
        cc.encrypt("secret")


def test_encrypt_refuses_dev_kid_first_in_mixed_ring(monkeypatch):
    _prod_dsn(monkeypatch)
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": f"dev:{base64.b64encode(b'0' * 32).decode()},{REAL_KEY_B64}"})

    with pytest.raises(RuntimeError, match="dev"):
        cc.encrypt("secret")


def test_encrypt_allows_dev_envelope_when_switch_explicitly_enabled(monkeypatch):
    _prod_dsn(monkeypatch)
    monkeypatch.setenv("GRAPE_ALLOW_DEV_ENVELOPE", "1")
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": "dev:" + base64.b64encode(b"0" * 32).decode()})

    sealed = cc.encrypt("secret")

    assert sealed.startswith("dev:")


def test_encrypt_with_real_kid_unchanged_under_forbid(monkeypatch):
    _prod_dsn(monkeypatch)
    monkeypatch.setattr(sc, "_load", lambda: {"credential_keys": f"cred1:{REAL_KEY_B64}"})

    sealed = cc.encrypt("secret")

    assert sealed.startswith("cred1:")
    assert cc.decrypt(sealed) == "secret"


def test_encrypt_refuses_plaintext_downgrade_in_forbidden_state(monkeypatch):
    _prod_dsn(monkeypatch)
    monkeypatch.setattr(sc, "_load", lambda: {})
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.ciphers.aead", None)

    with pytest.raises(RuntimeError, match="plaintext"):
        cc.encrypt("secret")


def test_encrypt_plaintext_downgrade_still_works_in_dev(monkeypatch):
    monkeypatch.setattr(sc, "_load", lambda: {})
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.ciphers.aead", None)

    assert cc.encrypt("secret") == "secret"



def test_encrypt_env_extra_fails_closed_end_to_end(monkeypatch):
    from src.domains.runtime.engine.env_extra_security import ENVELOPE_PREFIX, encrypt_env_extra

    _prod_dsn(monkeypatch)
    monkeypatch.setattr(sc, "_load", lambda: {
        "credential_keys": "dev:" + base64.b64encode(b"0" * 32).decode()})

    with pytest.raises(RuntimeError, match="env_extra 加密失败"):
        encrypt_env_extra({"SECRET_AK": "x"})


def test_encrypt_env_extra_dev_mode_roundtrip_unchanged(monkeypatch):
    from src.domains.runtime.engine.env_extra_security import (
        ENVELOPE_PREFIX, decrypt_env_extra, encrypt_env_extra)

    monkeypatch.setattr(sc, "_load", lambda: {})
    env = {"GRAPE_SESSION_TOKEN": "tk_x", "MY_API_KEY": "sek"}

    sealed = encrypt_env_extra(env)

    assert sealed.startswith(ENVELOPE_PREFIX)
    assert "tk_x" not in sealed and "sek" not in sealed
    assert decrypt_env_extra(sealed) == env
