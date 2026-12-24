"""P1-7 2026-12-19：Probe claim 同 provider 互斥 + 入队原子去重（真实 SQL）。"""
import json
from datetime import datetime, timedelta, timezone

import pytest

import src.domains.mgmt.public as mg
from src.domains.mgmt.admin.global_workers_routes import _insert_probe_job_if_absent
from src.kernel import db_registry

PID = "p1c-prov"
TID = "tpl-p1c"
NOW = datetime.now(timezone.utc)


def _seed():
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (PID,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID,))
        c.execute("INSERT INTO grape_t_sandbox_provider_config "
                  "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                  "max_sandboxes, updated_by, runtime_credential_id, validation_status) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (PID, "p1c", "devbox", "", "", "{}", 1, 10, "p1c", 0, "valid"))
        for jid in ("p1c-job-1", "p1c-job-2"):
            c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                      "(id, provider_id, template_db_id, template_ref, status, created_by, "
                      "created_at, updated_at, executor, job_type, attempt) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (jid, PID, TID, "tpl-ref", "queued", "admin",
                       NOW.isoformat(), NOW.isoformat(), "worker", "probe", 0))


@pytest.fixture(autouse=True)
def _setup():
    _seed()
    yield
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (PID,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID,))


def test_second_claim_skipped_while_provider_running():
    first = mg.claim_sandbox_probe_job([PID], worker_name="w1", credential_id=1)
    assert first and first[0]["status"] == "running"
    second = mg.claim_sandbox_probe_job([PID], worker_name="w2", credential_id=2)
    assert second == [], "同 provider 已有 running 时第二个 claim 必须跳过"
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND status='running'", (PID,))
        assert int(c.fetchone()[0]) == 1


def test_expired_running_can_be_reclaimed():
    first = mg.claim_sandbox_probe_job([PID], worker_name="w1", credential_id=1)
    assert first
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET lease_until=? WHERE id=?",
                  (past, first[0]["job_id"]))
    again = mg.claim_sandbox_probe_job([PID], worker_name="w2", credential_id=2)
    assert again and again[0]["status"] == "running"
    assert again[0]["job_id"] == first[0]["job_id"]
    assert int(again[0]["attempt"]) == 2


def test_enqueue_dedup_is_atomic():
    tid = "tpl-p1c-dedup"
    with db_registry.cursor_for("mgmt", write=True) as c:
        n1 = _insert_probe_job_if_absent(c, "p1c-new-1", PID, tid, "ref", "admin",
                                         NOW.isoformat(), "worker")
        n2 = _insert_probe_job_if_absent(c, "p1c-new-2", PID, tid, "ref", "admin",
                                         NOW.isoformat(), "worker")
    assert (n1, n2) == (1, 0)
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND template_db_id=? AND status IN ('queued','running')",
                  (PID, tid))
        assert int(c.fetchone()[0]) == 1