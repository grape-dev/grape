"""fix 3：validate_cred 状态机的 P0 回归（延迟校验）。

审查结论：
1. ``read_states`` 把任何 ``status='running'`` 的 validate_cred job 当活跃：
   Worker 崩溃后 lease 早已过期，页面仍永远 validating（revalidate 永久 409）。
2. 配置变更（endpoint/key）后，在途 job 的结论仍然落库：旧 Key 的探活结果给新
   Key 背书（假绿）。
3. ``apply_result`` 顺手改写 ``enabled``（invalid→0、valid→1），把校验结论和
   管理员显式开关耦在一起。
4. validate_cred 进 dead_letter 后 Provider 永远 pending/validating，没有任何
   可见错误态。

本文件逐条看护（含配置指纹写进 payload、旧指纹 job 作废、同指纹幂等去重）。
"""
from __future__ import annotations

import base64
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      base64.urlsafe_b64encode(bytes(range(32))).decode())

from src.kernel.session_manager import db, db_lock


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mk_provider(*, validation_status="pending", enabled=1,
                 endpoint="https://old.example", api_key_enc="enc:old"):
    pid = f"vcp-{uuid.uuid4().hex[:12]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, owner_name, credential_uid) "
            "VALUES (?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", f"cred-{uuid.uuid4().hex[:8]}", "sandbox",
             "devbox", "active", "vcp-owner", str(uuid.uuid4())))
        cid = int(c.lastrowid)
        now = _now()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "vcp-test", "devbox", endpoint, api_key_enc, "{}", enabled, 10, cid,
             str(uuid.uuid4()), "review", now, now, "vcp", validation_status, "", ""))
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) "
            "VALUES (?,?,?,?,?)", (pid, cid, "primary", "vcp", now))
        db.commit()
    return pid, cid


def _cleanup(pid: str, cid: int) -> None:
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        c.execute("DELETE FROM audit_logs WHERE detail LIKE ?", (f"%{pid}%",))
        db.commit()


@pytest.fixture()
def env():
    pid, cid = _mk_provider()
    try:
        yield {"pid": pid, "cid": cid}
    finally:
        _cleanup(pid, cid)


def _row(pid: str):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT validation_status, validation_error, validated_at, enabled "
                  "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        return c.fetchone()


def _job(jid: str):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, payload_json, error FROM grape_t_sandbox_worker_jobs "
                  "WHERE id=?", (jid,))
        return c.fetchone()


def _insert_running_job(pid: str, cid: int, *, lease: str, payload: dict | None = None,
                        attempt: int = 1, max_attempts: int = 1,
                        claimed_by: str = "w-test", claim_cid: int = 0) -> str:
    jid = f"vj-{uuid.uuid4().hex[:12]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_worker_jobs "
            "(id, provider_id, job_type, status, claimed_by, claim_credential_id, "
            " lease_until, started_at, attempt, max_attempts, payload_json, created_at, "
            " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (jid, pid, "validate_cred", "running", claimed_by, claim_cid, lease,
             _now(), attempt, max_attempts,
             json.dumps(payload or {}), _now(), _now()))
        db.commit()
    return jid


# ── 1. running 按 lease_until 过期视为非活跃 ───────────────────────────────

def test_expired_running_lease_is_not_active(env):
    from src.domains.mgmt import provider_validation as pv
    past = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    _insert_running_job(env["pid"], env["cid"], lease=past)
    st = pv.read_states([env["pid"]])[env["pid"]]
    assert st["validation_job_active"] is False
    assert st["validation_status"] == "pending", st
    assert st["effective_state"] == "blocked_pending_validation"


def test_live_running_lease_still_derives_validating(env):
    from src.domains.mgmt import provider_validation as pv
    future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    _insert_running_job(env["pid"], env["cid"], lease=future)
    st = pv.read_states([env["pid"]])[env["pid"]]
    assert st["validation_job_active"] is True
    assert st["validation_status"] == "validating", st


# ── 2. 配置指纹：入队写入 / 配置变更作废旧 job / 回报校验 ────────────────────

def test_payload_carries_config_fingerprint(env):
    from src.domains.mgmt import provider_validation as pv
    from src.domains.mgmt.public import requeue_provider_validation
    fp = pv.config_fingerprint(env["pid"])
    assert len(fp) == 32 and fp
    info = requeue_provider_validation(env["pid"], env["cid"], "tester")
    assert info["queued"] is True, info
    row = _job(info["job_id"])
    payload = json.loads(row[1] or "{}")
    assert payload.get("config_fingerprint") == fp
    assert payload.get("credential_id") == env["cid"]


def test_config_change_cancels_inflight_job_and_requeues(env):
    """endpoint/key 变了 → 旧指纹 job cancelled，新指纹 job queued（不重复堆积）。"""
    from src.domains.mgmt import provider_validation as pv
    from src.domains.mgmt.public import requeue_provider_validation
    old_fp = pv.config_fingerprint(env["pid"])
    first = requeue_provider_validation(env["pid"], env["cid"], "tester")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_provider_config SET endpoint=?, api_key_enc=? "
                  "WHERE id=?", ("https://new.example", "enc:new", env["pid"]))
        db.commit()
    new_fp = pv.config_fingerprint(env["pid"])
    assert new_fp != old_fp
    second = requeue_provider_validation(env["pid"], env["cid"], "tester")
    assert second["queued"] is True and second["job_id"] != first["job_id"]
    # 旧 job 已作废；新 job 带新指纹
    assert _job(first["job_id"])[0] == "cancelled"
    assert json.loads(_job(second["job_id"])[1] or "{}").get("config_fingerprint") == new_fp
    # 同指纹再次 requeue → 幂等复用，不新增
    third = requeue_provider_validation(env["pid"], env["cid"], "tester")
    assert third["deduplicated"] is True and third["job_id"] == second["job_id"]


def test_apply_result_rejects_stale_fingerprint(env):
    """旧指纹结论不得给新配置背书：applied=False、状态不变。"""
    from src.domains.mgmt import provider_validation as pv
    old_fp = pv.config_fingerprint(env["pid"])
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_provider_config SET api_key_enc=? WHERE id=?",
                  ("enc:rotated", env["pid"]))
        db.commit()
    out = pv.apply_result(env["pid"], ok=True, fingerprint=old_fp, source="worker")
    assert out.get("stale") is True and out.get("applied") is False, out
    assert out.get("reason") == "config_changed"
    assert _row(env["pid"])[0] == "pending"
    # 新指纹结论正常落库
    ok = pv.apply_result(env["pid"], ok=True,
                         fingerprint=pv.config_fingerprint(env["pid"]), source="worker")
    assert ok["applied"] is True and _row(env["pid"])[0] == "valid"


# ── 3. enabled 与 validation_status 解耦 ───────────────────────────────────

def test_invalid_does_not_flip_enabled():
    pid, cid = _mk_provider(enabled=1)
    try:
        from src.domains.mgmt import provider_validation as pv
        out = pv.apply_result(pid, ok=False, error="401", source="worker")
        assert out["status"] == "invalid" and out.get("enabled_untouched") is True
        row = _row(pid)
        assert row[0] == "invalid" and int(row[3]) == 1, row
    finally:
        _cleanup(pid, cid)


def test_valid_does_not_reenable_manually_disabled_provider():
    pid, cid = _mk_provider(enabled=0)
    try:
        from src.domains.mgmt import provider_validation as pv
        out = pv.apply_result(pid, ok=True, source="worker")
        assert out["status"] == "valid"
        row = _row(pid)
        assert row[0] == "valid" and int(row[3]) == 0, row
    finally:
        _cleanup(pid, cid)


# ── 4. dead_letter 落可见错误态 ─────────────────────────────────────────────

def test_dead_letter_sets_visible_error_state(env):
    from src.domains.mgmt import provider_validation as pv
    from src.domains.mgmt.public import report_sandbox_probe_job
    fp = pv.config_fingerprint(env["pid"])
    future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    jid = _insert_running_job(env["pid"], env["cid"], lease=future,
                              payload={"provider_id": env["pid"],
                                       "credential_id": env["cid"],
                                       "config_fingerprint": fp},
                              attempt=1, max_attempts=1)
    out = report_sandbox_probe_job(jid, worker_name="w-test", status="failed",
                                   error="probe timeout")
    assert out["status"] == "dead_letter", out
    row = _row(env["pid"])
    assert row[0] == "invalid", f"dead_letter 必须落可见错误态: {row}"
    assert "dead_letter" in (row[1] or ""), row
    assert "probe timeout" in (row[1] or "")