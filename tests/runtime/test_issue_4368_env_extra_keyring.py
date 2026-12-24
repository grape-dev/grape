from __future__ import annotations

import base64
import logging
import os
import sys
import uuid

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.mgmt.auth import credential_crypto as cc
from src.domains.runtime.engine.env_extra_security import (
    ENVELOPE_PREFIX,
    ENV_EXTRA_CRYPTO_UNAVAILABLE,
    ENV_EXTRA_DECRYPT_FAILED,
    ENV_EXTRA_KEY_UNKNOWN,
    ENV_EXTRA_NOT_CONFIGURED,
    ENV_EXTRA_PLAINTEXT_INVALID,
    decrypt_env_extra_with_status,
    encrypt_env_extra,
)

DEV_KEY_B64 = "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="
REAL_KEY_B64 = base64.b64encode(b"r" * 32).decode()
BAD_ENVELOPE = ENVELOPE_PREFIX + "nokey:AAAAAAAAAAAAAAAA:AAAAAAAAAAAAAAAAAAAAAA=="


@pytest.fixture(autouse=True)
def _reset_crypto(monkeypatch):
    for _name in ("GRAPE_DSN_RUNTIME", "GRAPE_DSN_MGMT", "GRAPE_DSN_INSIGHT",
                  "DEVOPS_DB_URL", "DEVOPS_DB_NAME", "GRAPE_RUNTIME_DB_NAME",
                  "DEVOPS_DB_HOST", "GRAPE_HOST_ENV",
                  "GRAPE_ALLOW_DEV_ENVELOPE", "GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY",
                  "JWT_SECRET"):
        monkeypatch.delenv(_name, raising=False)
    import src.kernel.host_identity as _hi
    monkeypatch.setattr(_hi, "engine_host", lambda: "unit-host")
    cc._keys.clear()
    cc._current_key_id = ""
    cc._loaded = False
    cc._last_ordered = []
    yield
    cc._keys.clear()
    cc._current_key_id = ""
    cc._loaded = False
    cc._last_ordered = []


def _dev_keyring(monkeypatch):
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "get_credential_keys", lambda: f"dev:{DEV_KEY_B64}")
    monkeypatch.setattr(sc, "is_production", lambda: False)



def test_audit_keyring_reports_invalid_and_missing(monkeypatch, caplog):
    from src.kernel import security_config as sc

    monkeypatch.setattr(
        sc, "get_credential_keys",
        lambda: f"real:{REAL_KEY_B64},bad-no-sep,badshort:eA==")
    monkeypatch.setattr(sc, "is_production", lambda: False)
    monkeypatch.setenv(cc.REQUIRED_KIDS_ENV, "real,legacy-kid")

    with caplog.at_level(logging.WARNING):
        res = cc.audit_keyring()

    assert res["kids"] == ["real"]
    assert res["current"] == "real"
    assert res["missing"] == ["legacy-kid"]
    assert set(res["invalid"]) == {"#2(no-kid)", "badshort(bad-length)"}
    assert "legacy-kid" in caplog.text
    assert "badshort" in caplog.text


def test_audit_keyring_no_required_kids_is_quiet(monkeypatch, caplog):
    from src.kernel import security_config as sc

    monkeypatch.setattr(sc, "get_credential_keys", lambda: f"real:{REAL_KEY_B64}")
    monkeypatch.setattr(sc, "is_production", lambda: False)
    monkeypatch.delenv(cc.REQUIRED_KIDS_ENV, raising=False)

    with caplog.at_level(logging.WARNING):
        res = cc.audit_keyring()

    assert res["missing"] == [] and res["invalid"] == []
    assert "missing historical kids" not in caplog.text


def test_invalid_keyring_entry_never_echoes_raw_key_material(monkeypatch, caplog):
    from src.kernel import security_config as sc

    bare_key = REAL_KEY_B64
    monkeypatch.setattr(
        sc, "get_credential_keys", lambda: f"real:{REAL_KEY_B64},{bare_key}")
    monkeypatch.setattr(sc, "is_production", lambda: False)
    monkeypatch.delenv(cc.REQUIRED_KIDS_ENV, raising=False)

    with caplog.at_level(logging.WARNING):
        res = cc.audit_keyring()

    assert bare_key not in caplog.text
    assert all(bare_key not in item for item in res["invalid"])


def test_startup_audit_never_raises(monkeypatch):
    monkeypatch.setattr(cc, "audit_keyring", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    cc.startup_audit()



def test_production_skips_dev_as_current_signing_key(monkeypatch):
    pytest.importorskip("cryptography")
    from src.kernel import security_config as sc

    monkeypatch.setattr(
        sc, "get_credential_keys",
        lambda: f"dev:{DEV_KEY_B64},real:{REAL_KEY_B64}")
    monkeypatch.setattr(sc, "is_production", lambda: True)

    kid, _key = cc._get_current_key()
    assert kid == "real"
    sealed = cc.encrypt("secret-value")
    assert sealed.startswith("real:")
    assert "secret-value" not in sealed


def test_production_only_dev_still_rejected(monkeypatch):
    from src.kernel import security_config as sc

    monkeypatch.setattr(sc, "get_credential_keys", lambda: f"dev:{DEV_KEY_B64}")
    monkeypatch.setattr(sc, "is_production", lambda: True)

    with pytest.raises(RuntimeError):
        cc._get_current_key()


def test_production_reselects_non_dev_when_latched_as_dev(monkeypatch):
    pytest.importorskip("cryptography")
    from src.kernel import security_config as sc

    monkeypatch.setattr(
        sc, "get_credential_keys", lambda: f"dev:{DEV_KEY_B64},real:{REAL_KEY_B64}")
    monkeypatch.setattr(sc, "is_production", lambda: True)
    cc._keys.update({"dev": base64.b64decode(DEV_KEY_B64),
                     "real": base64.b64decode(REAL_KEY_B64)})
    cc._current_key_id = "dev"
    cc._last_ordered = ["hkdf2-deadbeef"]
    cc._loaded = True

    sealed = cc.encrypt("secret-value")
    assert sealed.startswith("real:")
    assert cc._current_key_id == "real"


@pytest.mark.parametrize("legacy_kid", ["derived", "derived-1234abcd", "hkdf2-1234abcd"])
def test_production_reselects_derived_family_when_latched(monkeypatch, legacy_kid):
    pytest.importorskip("cryptography")
    from src.kernel import security_config as sc

    monkeypatch.setattr(sc, "is_production", lambda: True)
    cc._keys.update({legacy_kid: base64.b64decode(DEV_KEY_B64),
                     "real": base64.b64decode(REAL_KEY_B64)})
    cc._current_key_id = legacy_kid
    cc._last_ordered = ["hkdf2-deadbeef"]
    cc._loaded = True

    sealed = cc.encrypt("secret-value")
    assert sealed.startswith("real:")
    assert cc._current_key_id == "real"


def test_get_current_key_reselect_uses_ring_not_stale_audit_order(monkeypatch):
    from src.kernel import security_config as sc

    monkeypatch.setattr(sc, "is_production", lambda: True)
    cc._keys.update({"real": base64.b64decode(REAL_KEY_B64)})
    cc._current_key_id = ""
    cc._last_ordered = ["dev", "hkdf2-deadbeef"]
    cc._loaded = True

    kid, _key = cc._get_current_key()
    assert kid == "real"


def test_production_keeps_derived_family_when_derived_override_set(monkeypatch):
    pytest.importorskip("cryptography")
    from src.kernel import security_config as sc

    monkeypatch.setattr(sc, "is_production", lambda: True)
    monkeypatch.setenv("GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY", "1")
    cc._keys.update({"hkdf2-1234abcd": base64.b64decode(DEV_KEY_B64),
                     "real": base64.b64decode(REAL_KEY_B64)})
    cc._current_key_id = "hkdf2-1234abcd"
    cc._loaded = True

    sealed = cc.encrypt("secret-value")
    assert sealed.startswith("hkdf2-1234abcd:")


def test_production_only_derived_rejected_even_with_dev_override(monkeypatch):
    pytest.importorskip("cryptography")
    from src.kernel import security_config as sc

    monkeypatch.setattr(sc, "is_production", lambda: True)
    monkeypatch.setenv("GRAPE_ALLOW_DEV_ENVELOPE", "1")
    monkeypatch.delenv("GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY", raising=False)
    cc._keys.update({"hkdf2-1234abcd": base64.b64decode(DEV_KEY_B64)})
    cc._current_key_id = "hkdf2-1234abcd"
    cc._loaded = True

    with pytest.raises(cc.KeyringConfigError):
        cc.encrypt("secret-value")


@pytest.mark.parametrize("derived_kid", ["derived", "derived-1234abcd", "hkdf2-1234abcd"])
def test_encrypt_final_gate_rejects_derived_family_when_only_dev_override_set(
        monkeypatch, derived_kid):
    pytest.importorskip("cryptography")
    from src.kernel import security_config as sc

    monkeypatch.setattr(sc, "is_production", lambda: True)
    monkeypatch.setenv("GRAPE_ALLOW_DEV_ENVELOPE", "1")
    monkeypatch.delenv("GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY", raising=False)
    monkeypatch.setattr(cc, "_ensure_signable_key",
                        lambda: (derived_kid, base64.b64decode(DEV_KEY_B64)))

    with pytest.raises(cc.KeyringConfigError, match="derived"):
        cc.encrypt("secret-value")



def test_status_not_configured_for_empty_values():
    assert decrypt_env_extra_with_status("") == ({}, ENV_EXTRA_NOT_CONFIGURED)
    assert decrypt_env_extra_with_status(None) == ({}, ENV_EXTRA_NOT_CONFIGURED)


def test_status_ok_for_valid_envelope(monkeypatch):
    _dev_keyring(monkeypatch)
    raw = encrypt_env_extra({"A": "1"})
    assert decrypt_env_extra_with_status(raw) == ({"A": "1"}, "")


def test_unknown_kid_status_and_warning_is_locatable(monkeypatch, caplog):
    _dev_keyring(monkeypatch)
    monkeypatch.setattr("src.kernel.host_identity.engine_host", lambda: "unit-host")

    with caplog.at_level(logging.WARNING):
        env, status = decrypt_env_extra_with_status(
            BAD_ENVELOPE, task_id="t_4368", credential_id=7)

    assert env == {} and status == ENV_EXTRA_KEY_UNKNOWN
    for token in ("t_4368", "credential_id=7", "unit-host", "nokey", ENV_EXTRA_KEY_UNKNOWN):
        assert token in caplog.text, f"WARNING 缺少定位字段: {token}"


def test_corrupt_envelope_status_distinguishes_decrypt_failure(monkeypatch):
    pytest.importorskip("cryptography")
    _dev_keyring(monkeypatch)
    raw = ENVELOPE_PREFIX + f"dev:AAAAAAAAAAAAAAAA:AAAAAAAAAAAAAAAAAAAAAA=="
    env, status = decrypt_env_extra_with_status(raw, task_id="t_corrupt")
    assert env == {} and status == ENV_EXTRA_DECRYPT_FAILED


def test_crypto_unavailable_status_when_library_missing(monkeypatch):
    def _raise(_text):
        raise RuntimeError("cryptography library not installed, cannot decrypt")

    monkeypatch.setattr(cc, "decrypt", _raise)
    env, status = decrypt_env_extra_with_status(
        ENVELOPE_PREFIX + "real:AAAAAAAAAAAAAAAA:AAAAAAAAAAAAAAAAAAAAAA==")
    assert env == {} and status == ENV_EXTRA_CRYPTO_UNAVAILABLE


def test_keyring_refusal_maps_to_key_unknown_not_crypto_unavailable(monkeypatch):
    def _raise(_text):
        raise cc.KeyringConfigError("refusing built-in 'dev' in production")

    monkeypatch.setattr(cc, "decrypt", _raise)
    env, status = decrypt_env_extra_with_status(
        ENVELOPE_PREFIX + "dev:AAAAAAAAAAAAAAAA:AAAAAAAAAAAAAAAAAAAAAA==")
    assert env == {} and status == ENV_EXTRA_KEY_UNKNOWN


def test_unparseable_plaintext_row_has_distinct_status():
    env, status = decrypt_env_extra_with_status("not-json{")
    assert env == {} and status == ENV_EXTRA_PLAINTEXT_INVALID



def test_get_task_surfaces_env_extra_error(monkeypatch):
    _dev_keyring(monkeypatch)
    from src.domains.runtime.engine import service
    from src.kernel.session_manager import db, db_lock

    repo = f"gitcode:owner/test-4368-{uuid.uuid4().hex[:6]}"
    tid = service.enqueue_task(
        agent_session_id=f"ses-4368-{uuid.uuid4().hex[:6]}", runtime_id=0,
        pool_agent_type="coding", repo_key=repo, agent_type="coding",
        skill="coding-cli", prompt="test", env_extra={"K": "v"}, user_id=0)
    try:
        with db_lock:
            db.cursor().execute(
                "UPDATE agent_tasks SET env_extra=? WHERE id=?", (BAD_ENVELOPE, tid))
            db.commit()
        task = service.get_task(tid)
        assert task["env_extra"] == {}
        assert task["env_extra_error"] == ENV_EXTRA_KEY_UNKNOWN
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (repo,))
            c.execute("DELETE FROM events WHERE repo_key=?", (repo,))
            c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (repo,))
            db.commit()


def test_task_detail_route_surfaces_env_extra_error(monkeypatch):
    from src.domains.runtime.routes import runtime as rt

    monkeypatch.setattr(rt.service, "get_task", lambda _tid: {
        "id": "t_detail_4368", "status": "failed", "agent_type": "coding",
        "skill": "coding-cli", "prompt": "p", "env_extra": {},
        "env_extra_error": ENV_EXTRA_KEY_UNKNOWN, "cwd": "/tmp/w",
        "repo_key": "gitcode:owner/repo", "issue_id": "#4368",
        "runtime_id": 0, "event_seq": 1, "server_url": "http://localhost",
    })
    monkeypatch.setattr(rt, "ensure_task_user_access", lambda *a, **k: None)

    res = rt.get_task_detail("t_detail_4368", user={"token_type": "admin"})
    assert res["env_extra_error"] == ENV_EXTRA_KEY_UNKNOWN
