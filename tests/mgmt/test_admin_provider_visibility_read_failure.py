"""_require_global_provider 三态判定：归属读失败 fail-open，确属他人仍 fail-closed。

回归：凭据归属查询抛异常时，update/delete/kill 曾把「读不出来」直接降级成
「不可见 → 404」，让 DB 抖动/跨域读失败伪装成 Provider 不存在，悬空 Provider
也失去清理入口。现在读失败必须放行并留 warning + audit；读取成功且确属
user/repo scope 的 Provider 仍按 404 拒绝（安全边界不变）。
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock

ADMIN = {"id": 9, "username": "console-admin"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mk_cred(scope: str = "global", owner: str = "vis-owner") -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, owner_name, credential_uid, scope) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", f"vis-cred-{uuid.uuid4().hex[:10]}", "sandbox",
             "cubesandbox", "active", owner, str(uuid.uuid4()), scope))
        cid = int(c.lastrowid)
        db.commit()
    return cid


def _mk_provider(*, scope: str = "global", with_worker: bool = False,
                 endpoint: str = "https://cube.example.test") -> "tuple[str, int]":
    pid = f"vis-{uuid.uuid4().hex[:12]}"
    cid = _mk_cred(scope)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, f"vis-{pid}", "cubesandbox", endpoint, "enc:key", "{}", 1, 10, cid,
             str(uuid.uuid4()), "review", _now(), _now(), "vis-owner", "valid", "",
             _now()))
        if with_worker:
            c.execute(
                "INSERT INTO grape_t_sandbox_provider_workers "
                "(provider_id, credential_id, role, created_by, created_at) "
                "VALUES (?,?,?,?,?)", (pid, cid, "primary", "vis-owner", _now()))
        db.commit()
    return pid, cid


def _cleanup(pid: str = "", cid: int = 0) -> None:
    with db_lock:
        c = db.cursor()
        if pid:
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            c.execute("DELETE FROM audit_logs WHERE detail LIKE ?", (f"%{pid}%",))
        if cid:
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _audit_rows(pid: str):
    with db_lock:
        return db.execute(
            "SELECT event_type, operator_id, detail FROM audit_logs "
            "WHERE event_type=? AND detail LIKE ? ORDER BY seq DESC",
            ("admin_provider_visibility_read_failed", f"%{pid}%")).fetchall()


def _assert_read_failure_evidence(caplog, pid: str) -> None:
    warned = [r for r in caplog.records
              if r.levelno >= logging.WARNING and pid in r.getMessage()
              and "LookupError" in r.getMessage()]
    assert warned, "归属读失败必须留下含 provider_id + 异常类型的 warning"
    rows = _audit_rows(pid)
    assert rows, "归属读失败必须写 audit 行"
    assert rows[0][0] == "admin_provider_visibility_read_failed"
    assert "LookupError" in (rows[0][2] or "")


def _raise_scope_read(*_a, **_k):
    raise LookupError("runtime credential scope read failed (simulated db jitter)")


def _assert_provider_not_found(exc: HTTPException) -> None:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    assert exc.status_code == 404
    assert detail.get("error_code") == "PROVIDER_NOT_FOUND"


@pytest.fixture()
def global_provider():
    pid, cid = _mk_provider(scope="global")
    try:
        yield pid, cid
    finally:
        _cleanup(pid, cid)


@pytest.fixture()
def user_provider():
    pid, cid = _mk_provider(scope="user", with_worker=True)
    try:
        yield pid, cid
    finally:
        _cleanup(pid, cid)


def test_update_read_failure_fails_open_and_audits(global_provider, monkeypatch, caplog):
    from src.domains.contracts import runtime_credentials_contract as rtc
    from src.domains.mgmt.admin.sandbox_providers import (
        ProviderUpdateBody,
        admin_update_provider,
    )
    pid, _cid = global_provider
    monkeypatch.setattr(rtc, "credential_scope_owner", _raise_scope_read)
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        out = admin_update_provider(
            pid, ProviderUpdateBody(name="renamed-by-admin"), admin=ADMIN)
    assert out["provider_id"] == pid
    assert out["name"] == "renamed-by-admin"
    _assert_read_failure_evidence(caplog, pid)


def test_delete_read_failure_fails_open_and_audits(global_provider, monkeypatch, caplog):
    from src.domains.contracts import runtime_credentials_contract as rtc
    from src.domains.mgmt.admin.sandbox_providers import admin_delete_provider
    pid, _cid = global_provider
    monkeypatch.setattr(rtc, "credential_scope_owner", _raise_scope_read)
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        out = admin_delete_provider(pid, admin=ADMIN)
    assert out["deleted"] is True
    _assert_read_failure_evidence(caplog, pid)


def test_kill_read_failure_fails_open_and_audits(global_provider, monkeypatch, caplog):
    from src.domains.contracts import runtime_credentials_contract as rtc
    from src.domains.contracts import sandbox_provider_contract as spc
    from src.domains.mgmt import public as mgmt_public
    from src.domains.mgmt.admin import executor_precheck as ep
    from src.domains.mgmt.admin.sandbox_providers import admin_global_sandbox_kill
    pid, _cid = global_provider
    monkeypatch.setattr(rtc, "credential_scope_owner", _raise_scope_read)
    monkeypatch.setattr(
        ep, "provider_executor_snapshots",
        lambda ids: {str(pid): {"executor_state": "online", "executor_count": 1}})
    monkeypatch.setattr(
        spc, "cloud_sandbox_kill_target", lambda sid: {"provider_id": pid})
    monkeypatch.setattr(
        mgmt_public, "run_sandbox_worker_job",
        lambda *a, **k: {"ok": True, "job_id": "vis-kill-job",
                         "result": {"status": "queued"}})
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        out = admin_global_sandbox_kill(pid, "vis-sandbox-1", admin=ADMIN)
    assert out["worker_job_id"] == "vis-kill-job"
    _assert_read_failure_evidence(caplog, pid)


def test_hidden_user_provider_remains_404_on_write_entries(user_provider, caplog):
    from src.domains.mgmt.admin.sandbox_providers import (
        ProviderUpdateBody,
        admin_delete_provider,
        admin_global_sandbox_kill,
        admin_update_provider,
    )
    pid, _cid = user_provider
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        with pytest.raises(HTTPException) as update_exc:
            admin_update_provider(
                pid, ProviderUpdateBody(name="not-allowed"), admin=ADMIN)
        with pytest.raises(HTTPException) as delete_exc:
            admin_delete_provider(pid, admin=ADMIN)
        with pytest.raises(HTTPException) as kill_exc:
            admin_global_sandbox_kill(pid, "vis-sandbox-1", admin=ADMIN)
    _assert_provider_not_found(update_exc.value)
    _assert_provider_not_found(delete_exc.value)
    _assert_provider_not_found(kill_exc.value)
    assert not _audit_rows(pid), "确属他人的拒绝不是读失败，不应写 fail-open 审计"


def test_missing_provider_remains_404_on_write_entries():
    from src.domains.mgmt.admin.sandbox_providers import (
        ProviderUpdateBody,
        admin_delete_provider,
        admin_global_sandbox_kill,
        admin_update_provider,
    )
    pid = f"vis-missing-{uuid.uuid4().hex[:12]}"
    with pytest.raises(HTTPException) as update_exc:
        admin_update_provider(pid, ProviderUpdateBody(name="x"), admin=ADMIN)
    with pytest.raises(HTTPException) as delete_exc:
        admin_delete_provider(pid, admin=ADMIN)
    with pytest.raises(HTTPException) as kill_exc:
        admin_global_sandbox_kill(pid, "vis-sandbox-1", admin=ADMIN)
    _assert_provider_not_found(update_exc.value)
    _assert_provider_not_found(delete_exc.value)
    _assert_provider_not_found(kill_exc.value)


def test_global_provider_write_passes_without_failure_audit(global_provider, caplog):
    from src.domains.mgmt.admin.sandbox_providers import (
        ProviderUpdateBody,
        admin_update_provider,
    )
    pid, _cid = global_provider
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        out = admin_update_provider(
            pid, ProviderUpdateBody(name="global-ok"), admin=ADMIN)
    assert out["name"] == "global-ok"
    assert not _audit_rows(pid)
    assert not [r for r in caplog.records if pid in r.getMessage()], \
        "读取成功时不应产生归属读失败告警"
