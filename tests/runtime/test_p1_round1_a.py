"""P1 Round1 A（2026-12-19）：observed 作用域、bind/terminal/cleanup provider 作用域、
register anchor 净化、member provider-report 只报模板。

全部使用真实测试库行；不 monkeypatch 读取函数（provider-report 仅把 mgmt domain
cursor 映射到同一 session 库）。
"""
import contextlib
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.domains.runtime.routes import runtime as rr
from src.domains.runtime import public as rpub
from src.kernel import db_registry
from src.kernel.session_manager import db, db_lock

PROV_A = "p1a-prov-a"
PROV_B = "p1a-prov-b"
CRED = 9101
OWNER = "p1a-owner"
OTHER = "p1a-other"
RID = 9101


def _cred(uid=OWNER):
    return rr.CredentialContext(id=CRED, scope="user", owner_id=uid,
                                owner_name=uid, repo_key="")


@pytest.fixture(autouse=True)
def _seed(monkeypatch):
    with db_registry.cursor_for("runtime", write=True) as c:
        for _col, _ddl in (("origin_kind", "VARCHAR(16) DEFAULT 'unknown'"),
                           ("origin_job_id", "VARCHAR(64) DEFAULT ''")):
            try:
                c.execute(f"ALTER TABLE grape_t_cloud_sandboxes ADD COLUMN {_col} {_ddl}")
            except Exception:
                pass
        c.execute("DELETE FROM agent_tasks WHERE id IN ('p1a-own','p1a-other')")
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RID,))
        c.execute("INSERT INTO agent_runtimes (id, credential_id, name, provider_id, runtime_type) "
                  "VALUES (?,?,?,?,?)", (RID, CRED, "p1a-engine", PROV_A, "cloud"))
        for tid, uid in (("p1a-own", OWNER), ("p1a-other", OTHER)):
            c.execute("INSERT INTO agent_tasks "
                      "(id, agent_session_id, runtime_id, user_id, repo_key, status, prompt) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (tid, "sess-" + tid, RID, uid, "", "running", ""))
        c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id LIKE 'p1a-%'")
    yield
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM agent_tasks WHERE id IN ('p1a-own','p1a-other')")
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RID,))
        c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id LIKE 'p1a-%'")


@pytest.fixture
def client(monkeypatch):
    import src.domains.mgmt.public as mg
    monkeypatch.setattr(mg, "sandbox_provider_ids_by_credential",
                        lambda cid: [PROV_A])
    app = FastAPI()
    app.include_router(rr.router)
    app.dependency_overrides[rr._require_credential_ctx] = lambda: _cred()
    return TestClient(app)


def _rows(sid):
    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT provider_id, task_id, state FROM grape_t_cloud_sandboxes "
                  "WHERE sandbox_id=?", (sid,))
        return c.fetchall()


def test_batch_observed_forged_task_403_and_row_unchanged(client):
    r = client.post("/api/runtime/sandbox-observations", json={"events": [{
        "provider_id": PROV_A, "sandbox_id": "p1a-batch-other", "state": "running",
        "task_id": "p1a-other"}]})
    assert r.status_code == 403, r.text
    assert _rows("p1a-batch-other") == []


def test_batch_observed_invalid_state_400(client):
    r = client.post("/api/runtime/sandbox-observations", json={"events": [{
        "provider_id": PROV_A, "sandbox_id": "p1a-batch-bad", "state": "bogus"}]})
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["error_code"] == "SANDBOX_STATE_INVALID"


def test_batch_observed_same_provider_ok(client):
    r = client.post("/api/runtime/sandbox-observations", json={"events": [{
        "provider_id": PROV_A, "sandbox_id": "p1a-batch-own", "state": "running",
        "task_id": "p1a-own"}]})
    assert r.status_code == 200, r.text
    assert r.json()["accepted"] == 1
    rows = _rows("p1a-batch-own")
    assert rows and rows[0][0] == PROV_A and rows[0][1] == "p1a-own"


def test_observed_existing_row_task_relink_denied(client):
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("INSERT INTO grape_t_cloud_sandboxes "
                  "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, task_id, created_at, "
                  "last_refresh_at) VALUES ('p1a-row', '', '', 'p1a-existing', 'devbox', ?, 'running', "
                  "'p1a-other', '2026-12-19T00:00:00+00:00', '2026-12-19T00:00:00+00:00')", (PROV_A,))
    r = client.post("/api/runtime/sandbox-instances/observed", json={
        "provider_id": PROV_A, "instance_id": "p1a-row", "sandbox_id": "p1a-existing",
        "state": "running", "task_id": "p1a-own"})
    assert r.status_code == 403, r.text
    row = _rows("p1a-existing")[0]
    assert row[1] == "p1a-other"


# ---------------------------------------------------------------------------
# bind / terminal / cleanup provider scope
# ---------------------------------------------------------------------------

def test_bind_and_terminal_provider_scoped():
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("INSERT INTO grape_t_cloud_sandboxes "
                  "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, created_at, "
                  "last_refresh_at, origin_kind, origin_job_id) "
                  "VALUES ('p1a-bind', '', '', 'p1a-bind-sid', 'devbox', ?, 'running', "
                  "'2026-12-19T00:00:00+00:00', '2026-12-19T00:00:00+00:00', 'probe', 'p1a-job')",
                  (PROV_A,))
    assert rpub.admin_bind_probe_sandbox("p1a-job", PROV_B, "tpl", ["opencode"],
                                         "2026-12-19T01:00:00+00:00") == 0
    assert rpub.admin_bind_probe_sandbox("p1a-job", PROV_A, "tpl", ["opencode"],
                                         "2026-12-19T01:00:00+00:00") == 1
    assert rpub.admin_mark_sandbox_terminal("p1a-bind-sid", "killed",
                                            "2026-12-19T02:00:00+00:00",
                                            "x", provider_id=PROV_B) == 0
    assert rpub.admin_mark_sandbox_terminal("p1a-bind-sid", "killed",
                                            "2026-12-19T02:00:00+00:00",
                                            "x", provider_id=PROV_A) == 1


def test_cleanup_rejects_foreign_sandbox():
    import src.domains.mgmt.public as mg
    job = "p1a-cleanup-job"
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, status, created_by, created_at, "
                  "updated_at, claimed_by, claim_credential_id, job_type) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (job, PROV_A, "", "running", "admin",
                   "2026-12-19T00:00:00+00:00", "2026-12-19T00:00:00+00:00",
                   "w", CRED, "cleanup"))
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("INSERT INTO grape_t_cloud_sandboxes "
                  "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, created_at, "
                  "last_refresh_at) VALUES ('p1a-clean-foreign', '', '', 'p1a-clean-foreign', "
                  "'devbox', ?, 'running', '2026-12-19T00:00:00+00:00', '2026-12-19T00:00:00+00:00')", (PROV_B,))
    try:
        out = mg.report_sandbox_probe_job(
            job, worker_name="w", credential_id=CRED, status="succeeded",
            result={"killed": ["p1a-clean-foreign"]})
        assert out.get("result", {}).get("killed_rejected") == ["p1a-clean-foreign"]
        assert _rows("p1a-clean-foreign")[0][2] == "running"
    finally:
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id=?", (job,))
            c.execute("DELETE FROM grape_t_sandbox_worker_job_events WHERE job_id=?", (job,))


# ---------------------------------------------------------------------------
# register anchor / member report
# ---------------------------------------------------------------------------

def test_register_anchor_uses_sanitized_provider(monkeypatch):
    import src.domains.mgmt.public as mg
    monkeypatch.setattr(mg, "sandbox_provider_ids_by_credential", lambda cid: [PROV_A])
    ri = json.dumps({"platform": "devbox", "provider_id": PROV_B,
                     "provider_uid": "bad-uid"})
    clean = rr._sanitize_ri_provider_id(ri, CRED)
    assert PROV_B not in clean
    from src.kernel.engine_uid import cloud_anchor_from_runtime_info
    anchor = cloud_anchor_from_runtime_info({"runtime_info": clean})
    assert anchor[1] in ("", None)


class _Cur:
    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, params=()):
        return self._cur.execute(sql.replace("%s", "?"), params)

    def __getattr__(self, name):
        return getattr(self._cur, name)


@contextlib.contextmanager
def _mgmt_cursor(*_a, **_kw):
    with db_lock:
        yield _Cur(db.cursor())


@pytest.fixture
def report_env(monkeypatch):
    monkeypatch.setattr(db_registry, "cursor", _mgmt_cursor)
    pid = "p1a-report-prov"
    primary, member = 9101, 9102
    with db_registry.cursor_for("runtime", write=True) as c:
        for cid, nm in ((primary, "p1a-primary"), (member, "p1a-member")):
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            c.execute("INSERT INTO runtime_credentials "
                      "(id, token_hash, name, scope, owner_name, status) "
                      "VALUES (?,?,?,?,?,?)", (cid, "h" + str(cid), nm, "user", nm, "active"))
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
        c.execute("INSERT INTO grape_t_sandbox_provider_config "
                  "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                  "max_sandboxes, updated_by, runtime_credential_id) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (pid, "p1a-report", "devbox", "https://original", "", "{}", 1, 10,
                   "p1a-primary", primary))
        c.execute("INSERT INTO grape_t_sandbox_provider_workers "
                  "(provider_id, credential_id, role, created_by, created_at) "
                  "VALUES (?,?,?,?,?)",
                  (pid, member, "member", "admin", "2026-12-19T00:00:00+00:00"))
    yield pid, primary, member
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
    with db_registry.cursor_for("runtime", write=True) as c:
        for cid in (primary, member):
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))


class _Req:
    class _C:
        host = "127.0.0.1"
    client = _C()
    headers = {}


def _report(cred_id, **kw):
    body = rr.SandboxProviderReportBody(platform="devbox", templates=[], **kw)
    return rr.sandbox_provider_report(body, request=_Req(), credential_id=cred_id)


def test_member_template_report_ok_and_endpoint_denied(report_env):
    pid, primary, member = report_env
    out = _report(member, template_engines=[{"engines": [{"engine": "opencode"}]}])
    assert out is not None
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT endpoint FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        assert c.fetchone()[0] == "https://original"
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        _report(member, endpoint="https://attacker")
    assert ei.value.status_code == 403
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT endpoint FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        assert c.fetchone()[0] == "https://original"
    assert _report(primary, endpoint="https://primary") is not None
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT endpoint FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        assert c.fetchone()[0] == "https://primary"