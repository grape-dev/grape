from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

import src.domains.mgmt.public as mg
from src.kernel import db_registry

PID = "p1-4478-prov"
PID2 = "p1-4478-scan-prov"
SID = "p1-4478-sbx-killed"
SID2 = "p1-4478-sbx-failed"
CAPS = ["probe", "scan", "cleanup", "validate_cred", "kill_sandbox",
        "check_template", "health", "observe"]
WORKER = "p1-4478-worker"


def _now(offset: float = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset)).isoformat()


def _new_id(prefix: str = "p1") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _seed_provider(pid: str = PID, *, validation_status: str = "valid",
                   endpoint: str = "https://p1.example.test") -> None:
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, updated_by, runtime_credential_id, validation_status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "p1", "cubesandbox", endpoint, "", "{}", 1, 10, "p1-test", 0,
             validation_status))


def _seed_ledger(sandbox_id: str, *, state: str = "running",
                 provider_id: str = PID, task_id: str = "") -> None:
    now = _now()
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sandbox_id,))
        c.execute(
            "INSERT INTO grape_t_cloud_sandboxes "
            "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, "
            "created_at, last_refresh_at, desired_state, observed_at, generation, "
            "task_id, terminal_reason, tombstone_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"p1-row-{sandbox_id}", "25", "gitcode:p1/test", sandbox_id,
             "cubesandbox", provider_id, state, now, now, state, now, 1, task_id, "", ""))


def _ledger(sandbox_id: str):
    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT state, terminal_reason, tombstone_at FROM "
                  "grape_t_cloud_sandboxes WHERE sandbox_id=?", (sandbox_id,))
        return c.fetchone()


def _provider_status(pid: str = PID) -> str:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT validation_status FROM grape_t_sandbox_provider_config "
                  "WHERE id=?", (pid,))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def _job(job_id: str) -> dict:
    return mg.get_sandbox_worker_job(job_id) or {}


def _claim(*, pid: str = PID, capabilities=None, limit: int = 1):
    return mg.claim_sandbox_probe_job(
        [pid], worker_name=WORKER, credential_id=4478, worker_version="p1-1",
        capabilities=list(capabilities or CAPS), limit=limit)


def _seed_running(job_id: str, *, claimed_at: str, started_at: str = "",
                  updated_at: str = "", lease_until: str = "") -> None:
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute(
            "INSERT INTO grape_t_sandbox_worker_jobs "
            "(id, provider_id, template_db_id, status, job_type, created_at, updated_at, "
            "claimed_by, claimed_at, started_at, lease_until, attempt) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, PID, "", "running", "health", claimed_at,
             updated_at or claimed_at, "legacy-worker", claimed_at, started_at,
             lease_until, 1))


@pytest.fixture(autouse=True)
def _setup():
    _seed_provider(PID)
    _seed_provider(PID2)
    for sid in (SID, SID2):
        _seed_ledger(sid)
    try:
        yield
    finally:
        with db_registry.cursor_for("mgmt", write=True) as c:
            for pid in (PID, PID2):
                c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?",
                          (pid,))
                c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?",
                          (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        with db_registry.cursor_for("runtime", write=True) as c:
            for sid in (SID, SID2):
                c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sid,))



def test_kill_sandbox_success_writes_ledger_and_is_idempotent():
    first_job = mg.enqueue_sandbox_worker_job(
        PID, "kill_sandbox", "tester", payload={"sandbox_id": SID})
    claimed = _claim()
    assert claimed and claimed[0]["job_id"] == first_job

    out = mg.report_sandbox_probe_job(
        first_job, worker_name=WORKER, credential_id=4478, status="succeeded",
        result={"status": "killed", "sandbox_id": SID})
    assert out["status"] == "succeeded"
    row = _ledger(SID)
    assert row[0] == "killed", "kill 成功后 job 回报必须把台账置 killed"
    assert row[1] == "worker_kill_succeeded", "terminal_reason 必须记录来源"
    assert row[2], "终态时间戳必须写入"

    second_job = mg.enqueue_sandbox_worker_job(
        PID, "kill_sandbox", "tester", payload={"sandbox_id": SID})
    assert _claim()[0]["job_id"] == second_job
    out2 = mg.report_sandbox_probe_job(
        second_job, worker_name=WORKER, credential_id=4478, status="succeeded",
        result={"status": "killed", "sandbox_id": SID})
    assert out2["status"] == "succeeded"
    row2 = _ledger(SID)
    assert row2[0] == "killed" and row2[1] == "worker_kill_succeeded"


def test_kill_sandbox_failed_job_marks_ledger_kill_failed():
    job_id = mg.enqueue_sandbox_worker_job(
        PID, "kill_sandbox", "tester", payload={"sandbox_id": SID2})
    assert _claim()[0]["job_id"] == job_id

    out = mg.report_sandbox_probe_job(
        job_id, worker_name=WORKER, credential_id=4478, status="failed",
        error="platform kill timeout")
    assert out["status"] in ("queued", "dead_letter"), "失败必须进入重试/DLQ"
    row = _ledger(SID2)
    assert row[0] == "kill_failed", "kill 失败必须回写 kill_failed（槽位待清扫重试）"
    assert "failed" in (row[1] or "")


def test_kill_sandbox_worker_report_converges_associated_task():
    task_id = _new_id("task")
    _seed_ledger(SID, task_id=task_id)
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, status, prompt, "
            "repo_key, issue_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, f"p1-session-{task_id}", 1, "running", "p1 kill convergence",
             "gitcode:p1/test", "25", _now()))
    try:
        job_id = mg.enqueue_sandbox_worker_job(
            PID, "kill_sandbox", "tester", payload={"sandbox_id": SID})
        assert _claim()[0]["job_id"] == job_id
        out = mg.report_sandbox_probe_job(
            job_id, worker_name=WORKER, credential_id=4478, status="succeeded",
            result={"status": "killed", "sandbox_id": SID})
        assert out["status"] == "succeeded"
        assert _ledger(SID)[0] == "killed"
        with db_registry.cursor_for("runtime") as c:
            c.execute("SELECT status, exit_code, errors FROM agent_tasks WHERE id=?",
                      (task_id,))
            row = c.fetchone()
        assert row[0] == "failed", "Worker 回执 killed 必须同时收敛关联任务"
        assert int(row[1]) == -1
        assert "admin killed sandbox" in (row[2] or "")
    finally:
        with db_registry.cursor_for("runtime", write=True) as c:
            c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))



def test_redrive_validate_cred_resets_invalid_provider_to_pending():
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("UPDATE grape_t_sandbox_provider_config SET validation_status='invalid', "
                  "validation_error='old failure' WHERE id=?", (PID,))
    job_id = mg.enqueue_sandbox_worker_job(PID, "validate_cred", "tester")
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("UPDATE grape_t_sandbox_provider_config SET endpoint=? WHERE id=?",
                  ("https://fixed.example.test", PID))
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET status='dead_letter', attempt=5, "
                  "dead_letter_at=?, error='boom' WHERE id=?", (_now(), job_id))

    out = mg.redrive_sandbox_worker_job(job_id, operator="ops")
    assert out["redriven"] is True
    assert _provider_status() == "pending", \
        "redrive 必须把 invalid 重置为 pending，否则 claim_eligibility 不投递"

    claimed = _claim()
    assert claimed and claimed[0]["job_id"] == job_id, "重投后的 validate_cred 必须可领取"
    from src.domains.mgmt.provider_validation import config_fingerprint
    assert claimed[0]["payload"].get("config_fingerprint") == config_fingerprint(PID), \
        "redrive 必须刷新 job 指纹，否则新配置的校验结论被 stale 丢弃"



def _seed_template(pid: str, tid: str, *, review: str = "published",
                   enabled: int = 1) -> None:
    now = _now()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO grape_t_sandbox_templates "
            "(id, name, provider_id, template_id, alias, description, preinstalled, "
            "disk_size_mb, enabled, source, review_status, visibility, template_uid, "
            "source_status, probe_status, last_seen_at, source_checked_at, missing_since, "
            "created_at, updated_at, created_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, tid, pid, tid, "", "desc", "{}", 0, enabled, "admin", review,
             "global", tid, "ready", "ok", now, now, "", now, now, "test"))


def _template_row(tid: str):
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT enabled, review_status FROM grape_t_sandbox_templates WHERE id=?",
                  (tid,))
        return c.fetchone()


def test_truncated_scan_does_not_disable_unlisted_templates():
    _seed_template(PID2, "p1-tpl-seen")
    _seed_template(PID2, "p1-tpl-unlisted")

    out = mg.reconcile_sandbox_scan_result(
        PID2, [{"template_id": "p1-tpl-seen", "status": "ready"}], truncated=True)
    assert out["truncated"] is True and int(out["disabled"]) == 0
    assert _template_row("p1-tpl-unlisted") == (1, "published"), \
        "截断快照里没出现的模板不得被禁用"

    out2 = mg.reconcile_sandbox_scan_result(
        PID2, [{"template_id": "p1-tpl-seen", "status": "ready"}], truncated=False)
    assert int(out2["disabled"]) == 0, "scan 只刷新源状态，不改治理态"
    assert _template_row("p1-tpl-unlisted") == (1, "published")



def test_legacy_running_job_without_lease_is_reclaimed_after_cutoff():
    job_id = _new_id("legacy-stale")
    _seed_running(job_id, claimed_at=_now(-7200), started_at=_now(-7200),
                  updated_at=_now(-7200))
    claimed = _claim()
    assert claimed and claimed[0]["job_id"] == job_id, \
        "lease_until='' 的陈旧 running 行必须按 claimed_at 回退回收"
    assert claimed[0]["status"] == "running"


def test_recent_legacy_running_job_is_not_reclaimed():
    job_id = _new_id("legacy-fresh")
    _seed_running(job_id, claimed_at=_now(), started_at=_now(), updated_at=_now())
    assert _claim() == [], "刚领取且未超租约窗口的旧行不得被立刻重排（双执行）"
    assert _job(job_id)["status"] == "running"



def test_scan_business_failure_keeps_job_retryable(monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("reconcile boom")

    monkeypatch.setattr(mg, "reconcile_sandbox_scan_result", _boom)
    job_id = mg.enqueue_sandbox_worker_job(PID, "scan", "tester")
    assert _claim()[0]["job_id"] == job_id

    out = mg.report_sandbox_probe_job(
        job_id, worker_name=WORKER, credential_id=4478, status="succeeded",
        result={"templates": [{"template_id": "t1", "status": "ready"}]})
    assert out["status"] != "succeeded", "业务推进失败不得落 succeeded"
    row = _job(job_id)
    assert row["status"] in ("queued", "failed", "dead_letter")
    assert "business advance failed" in row["error"]


def test_validate_business_failure_keeps_provider_pending(monkeypatch):
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("UPDATE grape_t_sandbox_provider_config SET validation_status='pending' "
                  "WHERE id=?", (PID,))

    def _boom(*args, **kwargs):
        raise RuntimeError("apply boom")

    import src.domains.mgmt.provider_validation as pv
    monkeypatch.setattr(pv, "apply_result", _boom)
    job_id = mg.enqueue_sandbox_worker_job(PID, "validate_cred", "tester")
    assert _claim()[0]["job_id"] == job_id

    out = mg.report_sandbox_probe_job(
        job_id, worker_name=WORKER, credential_id=4478, status="succeeded",
        result={"status": "ok"})
    assert out["status"] != "succeeded"
    assert _provider_status() == "pending", "校验业务未落库时 Provider 不得被写成 valid"



def test_note_job_terminal_failure_ignores_stale_fingerprint():
    from src.domains.mgmt.provider_validation import (
        config_fingerprint, note_job_terminal_failure,
    )

    old_fp = config_fingerprint(PID)
    assert old_fp
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("UPDATE grape_t_sandbox_provider_config SET endpoint=? "
                  "WHERE id=?", ("https://changed.example.test", PID))
        c.execute("UPDATE grape_t_sandbox_provider_config SET validation_status='pending' "
                  "WHERE id=?", (PID,))
    new_fp = config_fingerprint(PID)
    assert new_fp != old_fp

    with db_registry.cursor_for("mgmt", write=True) as c:
        assert note_job_terminal_failure(
            c, PID, error="boom", attempts=5, fingerprint=old_fp) is False
    assert _provider_status() == "pending", "旧配置的终态失败不得把新配置判死"

    with db_registry.cursor_for("mgmt", write=True) as c:
        assert note_job_terminal_failure(
            c, PID, error="boom", attempts=5, fingerprint=new_fp) is True
    assert _provider_status() == "invalid"

def test_redrive_clears_stale_result_json():
    job_id = mg.enqueue_sandbox_worker_job(PID, "probe", "tester")
    try:
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute("UPDATE grape_t_sandbox_worker_jobs SET status='dead_letter', "
                      "result_json=?, error='boom', attempt=5 WHERE id=?",
                      ('{"probe": {"engines": ["old"]}}', job_id))
        out = mg.redrive_sandbox_worker_job(job_id, operator="ops")
        assert out["redriven"] is True
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT result_json FROM grape_t_sandbox_worker_jobs WHERE id=?",
                      (job_id,))
            assert (c.fetchone()[0] or "") == ""
    finally:
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))


def test_probe_create_failed_report_is_non_retryable_with_create_error_code():
    import json
    job_id = mg.enqueue_sandbox_worker_job(
        PID, "probe", "tester", payload={"template_ref": "tpl-1"})
    claimed = _claim()
    assert claimed and claimed[0]["job_id"] == job_id
    out = mg.report_sandbox_probe_job(
        job_id, worker_name=WORKER, credential_id=4478, status="failed",
        error="HTTP 403 template forbidden",
        result={"non_retryable": True, "create_failed": True})
    assert out["status"] == "failed" and out["retryable"] is False
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT status, result_json FROM grape_t_sandbox_worker_jobs WHERE id=?",
                  (job_id,))
        status, raw = c.fetchone()
    assert status == "failed"
    payload = json.loads(raw or "{}")
    assert payload["create_failed"] is True
    assert payload["non_retryable"] is True
    assert payload["error_code"] == "PROBE_CREATE_FAILED"


def test_probe_success_preserves_inconclusive_engine_marker(monkeypatch):
    import json
    from src.domains.contracts import sandbox_origin
    monkeypatch.setattr(
        sandbox_origin, "get_sandbox_origin_port",
        lambda: type("P", (), {"bind_probe_sandbox": lambda *a, **k: 1})())
    sched = []
    monkeypatch.setattr(mg, "schedule_sandbox_template_probe_jobs",
                        lambda *a, **k: sched.append(a) or {"scheduled": 0})
    job_id = mg.enqueue_sandbox_worker_job(
        PID, "probe", "tester", payload={"template_ref": "tpl-1"})
    claimed = _claim()
    assert claimed and claimed[0]["job_id"] == job_id
    out = mg.report_sandbox_probe_job(
        job_id, worker_name=WORKER, credential_id=4478, status="succeeded",
        engines=[{"engine": "opencode", "inconclusive": True}], result={})
    assert out["status"] == "succeeded"
    assert out["probe_status"] == "partial"
    assert sched == []
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT result_json FROM grape_t_sandbox_worker_jobs WHERE id=?",
                  (job_id,))
        raw = c.fetchone()[0]
    payload = json.loads(raw or "{}")
    assert payload["engines"] == ["opencode"]
    assert payload["probe_status"] == "partial"
    assert payload["inconclusive_engines"] == ["opencode"]
