"""P2-4/P2-5 最小回归：probe sandbox-status claim 身份 + 终态缓存。"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.domains.mgmt.admin.global_workers_routes as gw
import src.domains.mgmt.public as mg
from src.domains.runtime.routes import runtime as rr
from src.kernel import db_registry

P = "p2s-prov"
CRED_A, CRED_B = 9501, 9502
NOW = datetime.now(timezone.utc)


def _cred(cid, owner):
    return rr.CredentialContext(id=cid, scope="user", owner_id=owner,
                                owner_name=owner, repo_key="")


def _job(job_id, cid, claimed_by, started=None):
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, status, created_by, created_at, "
                  "started_at, updated_at, claimed_by, claim_credential_id, lease_until, "
                  "attempt, job_type) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (job_id, P, "", "running", "admin", (started or NOW).isoformat(),
                   (started or NOW).isoformat(), NOW.isoformat(), claimed_by, cid,
                   (NOW + timedelta(hours=1)).isoformat(), 1, "probe"))


@pytest.fixture(autouse=True)
def _seed(monkeypatch):
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id LIKE 'p2s-%'")
        c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id LIKE 'p2s-%'")
    with db_registry.cursor_for("runtime", write=True) as c:
        for cid, nm in ((CRED_A, "p2s-a"), (CRED_B, "p2s-b")):
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            c.execute("INSERT INTO runtime_credentials "
                      "(id, token_hash, name, scope, owner_name, status) VALUES (?,?,?,?,?,?)",
                      (cid, "h" + str(cid), nm, "user", nm, "active"))
    monkeypatch.setattr(mg, "sandbox_provider_ids_by_credential", lambda cid: [P])
    yield
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id LIKE 'p2s-%'")
        c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id LIKE 'p2s-%'")
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM runtime_credentials WHERE id IN (?,?)", (CRED_A, CRED_B))


def _post(cid, owner, job, sid):
    app = FastAPI()
    app.include_router(rr.router)
    app.dependency_overrides[rr._require_credential_ctx] = lambda: _cred(cid, owner)
    return TestClient(app).post(f"/api/runtime/probe-jobs/{job}/sandbox-status",
                                json={"provider_id": P, "sandbox_id": sid, "state": "creating"})


def test_other_credential_403_and_owner_200():
    _job("p2s-job", CRED_A, "p2s-a")
    r = _post(CRED_B, "p2s-b", "p2s-job", "p2s-other")
    assert r.status_code == 403 and r.json()["detail"]["error_code"] == "PROBE_JOB_CLAIM_MISMATCH"
    assert _post(CRED_A, "p2s-a", "p2s-job", "p2s-own").status_code == 200


def test_legacy_claimed_by_compat():
    _job("p2s-legacy", 0, "p2s-b")
    assert _post(CRED_B, "p2s-b", "p2s-legacy", "p2s-legacy-box").status_code == 200

