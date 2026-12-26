from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

import src.domains.mgmt.public as mg
from src.domains.mgmt.admin import global_workers_templates as tpl
from src.kernel import db_registry

PID = "scan-lease-prov"


def _now(offset: float = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset)).isoformat()


@pytest.fixture(autouse=True)
def _setup():
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (PID,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID,))
        c.execute("INSERT INTO grape_t_sandbox_provider_config "
                  "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                  "max_sandboxes, updated_by, runtime_credential_id, validation_status) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (PID, "scan-lease", "devbox", "", "", "{}", 1, 10, "test", 0, "valid"))
    yield
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (PID,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID,))


def _insert(job_id: str, *, status: str = "running", lease_until: str = "",
            attempt: int = 0, max_attempts: int = 5, claimed_by: str = "",
            provider_id: str = PID) -> None:
    now = _now()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute(
            "INSERT INTO grape_t_sandbox_worker_jobs "
            "(id, provider_id, status, job_type, created_at, updated_at, started_at, "
            " lease_until, claimed_by, claim_credential_id, attempt, max_attempts) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, provider_id, status, "scan", now, now, now,
             lease_until, claimed_by, 0, attempt, max_attempts))


def _row(job_id: str) -> dict:
    return mg.get_sandbox_worker_job(job_id) or {}


def test_unexpired_lease_is_not_reclaimed(monkeypatch):
    monkeypatch.setattr(tpl, "_maybe_purge_scan_jobs", lambda: None)
    job_id = "scan-lease-unexpired"
    _insert(job_id, lease_until=_now(3600), attempt=1, claimed_by="w-live")
    before = _row(job_id)

    released = tpl._expire_stale_scan_jobs(PID)

    row = _row(job_id)
    assert released == 0, "未过期租约不得计入回收数"
    assert row["status"] == "running", "未过期 lease 被误回收"
    assert row["claimed_by"] == "w-live", "回收不得清掉仍有效租约的 owner"
    assert row["attempts"] == before["attempts"] == 1
    assert row["lease_until"] == before["lease_until"]


def test_expired_lease_requeues_and_reclaim_bumps_attempt(monkeypatch):
    monkeypatch.setattr(tpl, "_maybe_purge_scan_jobs", lambda: None)
    job_id = "scan-lease-expired"
    _insert(job_id, lease_until=_now(-3600), attempt=1, claimed_by="w-dead")

    released = tpl._expire_stale_scan_jobs(PID)

    row = _row(job_id)
    assert released == 1
    assert row["status"] == "queued", "过期 lease 必须回 queued 等待 Worker 重领"
    assert row["claimed_by"] == "" and not row["lease_until"]
    assert row["attempts"] == 1, "回收本身不重复计 attempt（计数发生在 claim）"

    jobs = mg.claim_sandbox_probe_job([PID], worker_name="w-next", credential_id=9)
    assert jobs and jobs[0]["job_id"] == job_id
    assert jobs[0]["attempt"] == 2, "重新 claim 必须 attempt+1"
    assert _row(job_id)["status"] == "running"


def test_expired_lease_exhausted_attempts_goes_dead_letter(monkeypatch):
    monkeypatch.setattr(tpl, "_maybe_purge_scan_jobs", lambda: None)
    job_id = "scan-lease-exhausted"
    _insert(job_id, lease_until=_now(-3600), attempt=5, max_attempts=5,
            claimed_by="w-dead")

    tpl._expire_stale_scan_jobs(PID)

    row = _row(job_id)
    assert row["status"] == "dead_letter", "attempt 耗尽必须进 DLQ"
    assert row["dead_letter"] is True and row["dead_letter_at"]
    assert mg.claim_sandbox_probe_job([PID], worker_name="w-next", credential_id=9) == []


def test_wait_scan_job_timeout_does_not_mark_failed(monkeypatch):
    job_id = "scan-lease-wait-timeout"
    _insert(job_id, lease_until=_now(-3600), attempt=1, claimed_by="w-slow")
    before = _row(job_id)

    reconcile_calls = []
    monkeypatch.setattr(tpl, "_reconcile_scan_job",
                        lambda *a, **k: reconcile_calls.append((a, k)))
    monkeypatch.setattr(tpl, "WORKER_SCAN_TIMEOUT_SEC", 5)
    ticks = iter(range(0, 100))
    monkeypatch.setattr(time, "time", lambda: next(ticks))
    monkeypatch.setattr(time, "sleep", lambda *_a, **_k: None)

    tpl._wait_scan_job(job_id, PID, {"username": "tester"})

    row = _row(job_id)
    assert row["status"] == before["status"] == "running", "等待超时不得改 failed"
    assert row["error"] == before["error"]
    assert reconcile_calls == [], "未收到 succeeded 回报不得 reconcile"


def test_report_scan_success_calls_reconcile(monkeypatch):
    job_id = "scan-lease-report-ok"
    _insert(job_id, status="running", lease_until=_now(3600), attempt=1,
            claimed_by="w-scan")
    seen = []

    def _fake_reconcile(provider_id, live_templates, *, actor=""):
        seen.append((provider_id, list(live_templates), actor))
        return {"scanned": 1, "valid": 1, "added": 1, "disabled": 0, "updated": 0}

    monkeypatch.setattr(mg, "reconcile_sandbox_scan_result", _fake_reconcile)

    out = mg.report_sandbox_probe_job(
        job_id, worker_name="w-scan", status="succeeded", credential_id=0,
        result={"templates": [{"template_id": "tpl-1", "name": "t1"}]})

    assert out["status"] == "succeeded"
    assert seen == [(PID, [{"template_id": "tpl-1", "name": "t1"}], "w-scan")], \
        "scan 成功回报必须触发一次 reconcile，且带原 templates 与 actor"
    assert _row(job_id)["status"] == "succeeded"


def test_wait_scan_job_skips_job_already_written_back(monkeypatch):
    job_id = "scan-lease-wait-written"
    _insert(job_id, status="succeeded", attempt=1, claimed_by="w-scan")
    import json as _json
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET result_json=? WHERE id=?",
                  (_json.dumps({"templates": [{"template_id": "tpl-1"}],
                                "scan": {"scanned": 1, "valid": 1, "added": 1}}), job_id))
    calls = []
    monkeypatch.setattr(tpl, "_reconcile_scan_job",
                        lambda *a, **k: calls.append((a, k)))

    tpl._wait_scan_job(job_id, PID, {"username": "tester"})

    assert calls == [], "已由 writeback 写完计数的 job 不得被等待线程二次 reconcile"


def test_wait_scan_job_reconciles_succeeded_without_writeback_marker(monkeypatch):
    job_id = "scan-lease-wait-legacy"
    _insert(job_id, status="succeeded", attempt=1, claimed_by="w-scan")
    calls = []
    monkeypatch.setattr(tpl, "_reconcile_scan_job",
                        lambda *a, **k: calls.append((a, k)))

    tpl._wait_scan_job(job_id, PID, {"username": "tester"})

    assert len(calls) == 1, "缺 writeback 标记时必须兜底 reconcile"
