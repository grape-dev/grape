"""fix 4：member 凭据不得误删 primary 的 relay Key（devbox）。

审查结论（P0）：``_credential_provider_extra`` / ``revoke`` / ``reissue`` /
``invalid_cleanup`` 只看「凭据有没有 Provider」，不看绑定角色。member（同
Provider 的其他 Worker）读到的 ``extra_config.relay_key_id`` 是 primary 签发
的 Key——member 的吊销/换发/invalid-cleanup 会把别人的 Key 删掉。

本文件看护：只认 ``role in ('primary','legacy')``；member 一律返回 {} / None，
且凭据换发直接 409（不触达 relay）。
"""
from __future__ import annotations

import base64
import os
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      base64.urlsafe_b64encode(bytes(range(32))).decode())

from src.kernel.session_manager import db, db_lock

from src.domains.mgmt.routes import devbox as dv


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mk_cred(name: str) -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, owner_name, credential_uid) "
            "VALUES (?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", name, "sandbox", "devbox", "active",
             "member-owner", str(uuid.uuid4())))
        db.commit()
        return int(c.lastrowid)


def _mk_provider(primary_cid: int, member_cid: int):
    pid = f"mk-{uuid.uuid4().hex[:12]}"
    extra = {"relay_key_id": "rk-primary", "relay_key_name": "dbx-primary"}
    with db_lock:
        c = db.cursor()
        now = _now()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "mk-test", "devbox", "https://devbox.example", "enc:key",
             json_dumps(extra), 1, 10, primary_cid, str(uuid.uuid4()), "review",
             now, now, "mk", "invalid", "401", ""))
        c.execute("INSERT INTO grape_t_sandbox_provider_workers "
                  "(provider_id, credential_id, role, created_by, created_at) "
                  "VALUES (?,?,?,?,?)", (pid, primary_cid, "primary", "mk", now))
        c.execute("INSERT INTO grape_t_sandbox_provider_workers "
                  "(provider_id, credential_id, role, created_by, created_at) "
                  "VALUES (?,?,?,?,?)", (pid, member_cid, "member", "mk", now))
        db.commit()
    return pid


def json_dumps(obj) -> str:
    import json
    return json.dumps(obj)


@pytest.fixture()
def env(monkeypatch):
    primary = _mk_cred(f"mk-primary-{uuid.uuid4().hex[:6]}")
    member = _mk_cred(f"mk-member-{uuid.uuid4().hex[:6]}")
    pid = _mk_provider(primary, member)
    # relay 端点/账号读取本地桩（未配置 relay 时 revoke 会在 cleanup_url 处 404，
    # 那是门控语义，与本用例的「member 不触达 relay」判据无关）。
    monkeypatch.setattr(dv, "_relay_base", lambda: "https://relay.test")
    calls: list = []
    monkeypatch.setattr(dv, "_relay_delete_key",
                        lambda ak, sk, key_id: calls.append(key_id) or True)
    monkeypatch.setattr(dv, "_owner_aks_for_cleanup", lambda cid, owner="": ("ak", "sk"))
    try:
        yield {"pid": pid, "primary": primary, "member": member, "deleted": calls}
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            c.execute("DELETE FROM runtime_credentials WHERE id IN (?,?)", (primary, member))
            db.commit()


def test_member_extra_is_empty_primary_sees_archive(env):
    assert dv._credential_provider_extra(env["member"]) == {}
    extra = dv._credential_provider_extra(env["primary"])
    assert extra.get("relay_key_id") == "rk-primary"


def test_member_revoke_does_not_delete_primary_key(env):
    out = dv.revoke_relay_key_for_credential(env["member"])
    assert out is None, out
    assert env["deleted"] == [], "member 吊销不得触达 relay"

    # 反证：primary 的吊销照旧回收（没有把能力一把关死）。
    out2 = dv.revoke_relay_key_for_credential(env["primary"])
    assert out2 and out2["status"] == "ok", out2
    assert env["deleted"] == ["rk-primary"]


def test_member_invalid_cleanup_is_noop(env):
    assert dv._credential_service.invalid_cleanup(env["member"], reclaim=False) is None
    assert dv._credential_service.invalid_cleanup(env["member"], reclaim=True) is None
    assert env["deleted"] == []


def test_member_reissue_is_rejected_without_relay_call(env):
    ref = SimpleNamespace(credential_id=env["member"], provider_id=env["pid"], scope="user")
    with pytest.raises(dv.HTTPException) as ei:
        dv._reissue_policy.reissue({"id": 1, "username": "member-owner"},
                                   {"scope": "user", "name": ""}, ref)
    assert ei.value.status_code == 409
    assert (ei.value.detail or {}).get("reason") == dv.REASON_REISSUE_REQUIRES_REVOKE
    assert env["deleted"] == [], "member 换发不得先删 primary 的 Key"


def test_binding_role_helper(env):
    assert dv._credential_binding_role(env["member"]) == "member"
    assert dv._credential_binding_role(env["primary"]) == "primary"