"""Issue #4368：env_extra 解密失败（kid=dev）可定位/可分辨 + 生产写侧禁发 dev 信封。

覆盖：
1. credential_crypto.audit_keyring：非法 kid 项 / GRAPE_REQUIRED_CREDENTIAL_KIDS
   缺失项都进结果并告警（不再静默跳过）；
2. 生产环境配置含 dev+real 时当前签发 kid 选 real；仅 dev 仍拒绝；
3. decrypt_env_extra_with_status 四态：正常 / 未配置 / 未知 kid / 损坏密文；
4. 未知 kid 的 WARNING 带 task_id / credential_id / host / kid；
5. service.get_task 读坏信封 → env_extra 为空且 env_extra_error 标明原因。
"""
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

from src.domains.mgmt.auth import credential_crypto as cc  # noqa: E402
from src.domains.runtime.engine.env_extra_security import (  # noqa: E402
    ENVELOPE_PREFIX,
    ENV_EXTRA_DECRYPT_FAILED,
    ENV_EXTRA_KEY_UNKNOWN,
    ENV_EXTRA_NOT_CONFIGURED,
    decrypt_env_extra_with_status,
    encrypt_env_extra,
)

DEV_KEY_B64 = "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="
REAL_KEY_B64 = base64.b64encode(b"r" * 32).decode()
BAD_ENVELOPE = ENVELOPE_PREFIX + "nokey:AAAAAAAAAAAAAAAA:AAAAAAAAAAAAAAAAAAAAAA=="


@pytest.fixture(autouse=True)
def _reset_crypto():
    cc._keys.clear()
    cc._current_key_id = ""
    cc._loaded = False
    yield
    cc._keys.clear()
    cc._current_key_id = ""
    cc._loaded = False


def _dev_keyring(monkeypatch):
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "get_credential_keys", lambda: f"dev:{DEV_KEY_B64}")
    monkeypatch.setattr(sc, "is_production", lambda: False)


# ─────────────────────────── 启动自检 ───────────────────────────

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
    assert set(res["invalid"]) == {"bad-no-sep", "badshort"}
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


# ─────────────────────────── 生产写侧收口 ───────────────────────────

def test_production_skips_dev_as_current_signing_key(monkeypatch):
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


# ─────────────────────────── 读侧原因码 / 告警 ───────────────────────────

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
    _dev_keyring(monkeypatch)
    raw = ENVELOPE_PREFIX + f"dev:AAAAAAAAAAAAAAAA:AAAAAAAAAAAAAAAAAAAAAA=="
    env, status = decrypt_env_extra_with_status(raw, task_id="t_corrupt")
    assert env == {} and status == ENV_EXTRA_DECRYPT_FAILED


# ─────────────────────────── get_task 出参 ───────────────────────────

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