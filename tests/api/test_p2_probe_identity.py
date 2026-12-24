"""P2 2026-12-19：probe claim 身份 / 终态缓存失效 / register provider 绑定。

并入 p2_round2：probe status 身份与 origin、终态 purge/保留期、origin 回填批处理、
mgmt 代执行路径缺席守卫。"""
import contextlib
import json
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.domains.runtime.routes import runtime as rr
from src.kernel import db_registry

# 合并导入（来自并入的同族测试文件）
from datetime import datetime, timedelta, timezone

import src.domains.mgmt.admin.global_workers_routes as gw

import src.domains.mgmt.public as mg

import src.domains.runtime.public as rpub


PROV = "prov-p2"
CRED_OWN = 9006
CRED_OTHER = 9007


def _now():
    return datetime.now(timezone.utc).isoformat()


def _insert_job(job_id, *, claim_cid=CRED_OWN, claimed_by="winner", status="running",
                job_type="health", lease="2099-01-01T00:00:00+00:00"):
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute(
            "INSERT INTO grape_t_sandbox_worker_jobs "
            "(id, provider_id, template_db_id, template_ref, status, created_by, created_at, "
            "started_at, updated_at, claimed_by, claim_credential_id, attempt, worker_version, "
            "lease_until, job_type) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, PROV, "tpl-db", "tpl-ref", status, "admin", _now(), _now(), _now(),
             claimed_by, int(claim_cid), 1, "", lease, job_type))


def _cleanup(job_id):
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        c.execute("DELETE FROM grape_t_sandbox_worker_job_events WHERE job_id=?", (job_id,))


def _job(job_id):
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT status, lease_until, claimed_by, claim_credential_id "
                  "FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        return c.fetchone()


@pytest.fixture(autouse=True)
def _bind_provider(monkeypatch):
    import src.domains.mgmt.public as mg
    monkeypatch.setattr(mg, "sandbox_provider_ids_by_credential",
                        lambda cid: [PROV] if int(cid) in (CRED_OWN, CRED_OTHER) else [])


def _client(cid):
    app = FastAPI()
    app.include_router(rr.router)
    app.dependency_overrides[rr._require_credential_ctx] = lambda: rr.CredentialContext(
        id=cid, scope="global", owner_name="", owner_id="", repo_key="")
    return TestClient(app, raise_server_exceptions=True)


def test_heartbeat_other_credential_denied_403():
    job = "p2-hb-other"
    _insert_job(job)
    try:
        before = _job(job)[1]
        r = _client(CRED_OTHER).post(f"/api/runtime/probe-jobs/{job}/heartbeat",
                                     json={"worker_name": "winner"})
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "PROBE_JOB_CLAIM_MISMATCH"
        assert _job(job)[1] == before, "冒名 heartbeat 不得续租"
    finally:
        _cleanup(job)


def test_heartbeat_claimant_allowed():
    job = "p2-hb-own"
    _insert_job(job)
    try:
        r = _client(CRED_OWN).post(f"/api/runtime/probe-jobs/{job}/heartbeat",
                                   json={"worker_name": "winner"})
        assert r.status_code == 200, r.text
        assert r.json()["lease_until"]
    finally:
        _cleanup(job)


def test_result_other_credential_denied_403_not_500():
    job = "p2-res-other"
    _insert_job(job)
    try:
        r = _client(CRED_OTHER).post(f"/api/runtime/probe-jobs/{job}/result",
                                     json={"status": "succeeded", "worker_name": "winner"})
        assert r.status_code == 403, r.text
        assert _job(job)[0] == "running", "冒名 result 不得改终态"
    finally:
        _cleanup(job)


def test_result_claimant_allowed_and_evicts_cache(monkeypatch):
    job = "p2-res-own"
    _insert_job(job)
    try:
        # 预置 running 身份缓存，验证终态落库后主动失效。
        import src.domains.mgmt.public as mg
        monkeypatch.setattr(mg, "sandbox_probe_job_context",
                            lambda jid: {"provider_id": PROV, "status": "running",
                                         "template_ref": "tpl-ref", "template_name": ""})
        rr._clear_probe_job_context_cache()
        assert rr._probe_job_context(job)["status"] == "running"
        assert job in rr._probe_job_context.__globals__["_probe_job_ctx_cache"]
        # sqlite 测试库的 rowcount 语义与 MySQL 不同：这里只验证路由的终态 evict 分支。
        monkeypatch.setattr(mg, "report_sandbox_probe_job",
                            lambda *a, **k: {"job_id": job, "status": "succeeded"})
        r = _client(CRED_OWN).post(f"/api/runtime/probe-jobs/{job}/result",
                                   json={"status": "succeeded", "worker_name": "winner"})
        assert r.status_code == 200, r.text
        assert job not in rr._probe_job_context.__globals__["_probe_job_ctx_cache"], \
            "终态 report 必须主动 evict 身份缓存"
    finally:
        rr._clear_probe_job_context_cache()
        _cleanup(job)


def test_legacy_job_claimed_by_exact_match():
    job = "p2-legacy"
    _insert_job(job, claim_cid=0, claimed_by="legacy-worker")
    try:
        r = _client(CRED_OTHER).post(f"/api/runtime/probe-jobs/{job}/heartbeat",
                                     json={"worker_name": "legacy-worker"})
        assert r.status_code == 200, r.text
        r = _client(CRED_OTHER).post(f"/api/runtime/probe-jobs/{job}/heartbeat",
                                     json={"worker_name": "other-name"})
        assert r.status_code == 403
    finally:
        _cleanup(job)


def test_terminal_job_context_not_cached(monkeypatch):
    import src.domains.mgmt.public as mg
    calls = []

    def _ctx(jid):
        calls.append(jid)
        return {"provider_id": PROV, "status": "succeeded"}
    monkeypatch.setattr(mg, "sandbox_probe_job_context", _ctx)
    rr._clear_probe_job_context_cache()
    assert rr._probe_job_context("p2-terminal")["status"] == "succeeded"
    assert rr._probe_job_context("p2-terminal")["status"] == "succeeded"
    assert len(calls) == 2, "终态不得进入 60s 缓存"


def test_evict_helper_clears_cache(monkeypatch):
    import src.domains.mgmt.public as mg
    monkeypatch.setattr(mg, "sandbox_probe_job_context",
                        lambda jid: {"provider_id": PROV, "status": "running"})
    rr._clear_probe_job_context_cache()
    rr._probe_job_context("p2-evict")
    assert "p2-evict" in rr._probe_job_context.__globals__["_probe_job_ctx_cache"]
    rr._evict_probe_job_context("p2-evict")
    assert "p2-evict" not in rr._probe_job_context.__globals__["_probe_job_ctx_cache"]


# ---------------------------------------------------------------------------
# P2-3 register provider binding
# ---------------------------------------------------------------------------

def test_register_sanitizes_unbound_provider(monkeypatch):
    import src.domains.mgmt.public as mg
    monkeypatch.setattr(mg, "sandbox_provider_ids_by_credential", lambda cid: [PROV])
    ri = json.dumps({"platform": "devbox", "provider_id": "prov-attacker",
                     "provider_uid": "uid-attacker", "template_id": "tpl"})
    out = rr._sanitize_ri_provider_id(ri, CRED_OWN)
    obj = json.loads(out)
    assert "provider_id" not in obj and "provider_uid" not in obj
    assert obj.get("platform") == "devbox" and obj.get("template_id") == "tpl"


def test_register_keeps_bound_provider(monkeypatch):
    import src.domains.mgmt.public as mg
    monkeypatch.setattr(mg, "sandbox_provider_ids_by_credential", lambda cid: [PROV])
    ri = json.dumps({"platform": "devbox", "provider_id": PROV, "provider_uid": "u"})
    assert json.loads(rr._sanitize_ri_provider_id(ri, CRED_OWN))["provider_id"] == PROV


def test_register_provider_lookup_failure_drops_id(monkeypatch):
    import src.domains.mgmt.public as mg

    def _boom(cid):
        raise RuntimeError("mgmt down")
    monkeypatch.setattr(mg, "sandbox_provider_ids_by_credential", _boom)
    out = json.loads(rr._sanitize_ri_provider_id(
        json.dumps({"platform": "devbox", "provider_id": PROV}), CRED_OWN))
    assert "provider_id" not in out

def test_claim_records_claim_credential_id(monkeypatch):
    """P2-1：claim 落库 claim_credential_id（同 provider 多凭据可区分）。"""
    import src.domains.mgmt.public as mg
    import src.domains.runtime.public as rtp
    job = "p2-claim-store"
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("INSERT OR REPLACE INTO grape_t_sandbox_provider_config "
                  "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                  "max_sandboxes, runtime_credential_id, updated_by) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (PROV, "p2-provider", "cubesandbox", "", "", "{}", 1, 10, 0, ""))
        c.execute(
            "INSERT INTO grape_t_sandbox_worker_jobs "
            "(id, provider_id, template_db_id, template_ref, status, created_by, "
            "created_at, updated_at, claimed_by, claim_credential_id, attempt, job_type) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (job, PROV, "tpl-db", "tpl-ref", "queued", "admin", _now(), _now(), "", 0, 0,
             "health"))
    monkeypatch.setattr(mg, "acquire_probe_claim_slot", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(rtp, "sandbox_provider_capacity_snapshot", lambda ids: [])
    try:
        r = _client(CRED_OWN).post("/api/runtime/probe-jobs/claim", json={})
        assert r.status_code == 200, r.text
        claimed = r.json()["job"]
        assert claimed and int(claimed["claim_credential_id"]) == CRED_OWN
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT claim_credential_id, claimed_by, status "
                      "FROM grape_t_sandbox_worker_jobs WHERE id=?", (job,))
            row = c.fetchone()
        assert int(row[0] or 0) == CRED_OWN and row[2] == "running"
    finally:
        _cleanup(job)
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PROV,))


# ----------------------------------------------------------------------------
# 合并自 tests/api/test_p2_round2.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

P = "p2r-prov"


CRED_A, CRED_B = 9401, 9402


JOB_A, JOB_LEGACY = "p2r-job-a", "p2r-job-legacy"


NOW = datetime.now(timezone.utc)


def _cred(cid, owner):
    return rr.CredentialContext(id=cid, scope="user", owner_id=owner,
                                owner_name=owner, repo_key="")


def _alter():
    with db_registry.cursor_for("runtime", write=True) as c:
        for col, ddl in (("origin_kind", "VARCHAR(16) DEFAULT 'unknown'"),
                         ("origin_job_id", "VARCHAR(64) DEFAULT ''")):
            try:
                c.execute(f"ALTER TABLE grape_t_cloud_sandboxes ADD COLUMN {col} {ddl}")
            except Exception:
                pass


def _job_round2(job_id, cid, claimed_by, status="running", started=None):
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, template_ref, status, created_by, "
                  "created_at, started_at, updated_at, claimed_by, claim_credential_id, "
                  "lease_until, attempt, job_type) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (job_id, P, "", "tpl-ref", status, "admin",
                   (started or NOW).isoformat(), (started or NOW).isoformat(),
                   NOW.isoformat(), claimed_by, cid,
                   (NOW + timedelta(hours=1)).isoformat(), 1, "probe"))


@pytest.fixture()
def _seed(monkeypatch):
    _alter()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id LIKE 'p2r-%'")
        c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id LIKE 'p2r-%'")
    with db_registry.cursor_for("runtime", write=True) as c:
        for cid, nm in ((CRED_A, "p2r-a"), (CRED_B, "p2r-b")):
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            c.execute("INSERT INTO runtime_credentials "
                      "(id, token_hash, name, scope, owner_name, status) VALUES (?,?,?,?,?,?)",
                      (cid, "h" + str(cid), nm, "user", nm, "active"))
    import src.domains.mgmt.public as _mg
    monkeypatch.setattr(_mg, "sandbox_provider_ids_by_credential", lambda cid: [P])
    yield
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id LIKE 'p2r-%'")
        c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id LIKE 'p2r-%'")
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM runtime_credentials WHERE id IN (?,?)", (CRED_A, CRED_B))


def _client_round2(cid, owner):
    app = FastAPI()
    app.include_router(rr.router)
    app.dependency_overrides[rr._require_credential_ctx] = lambda: _cred(cid, owner)
    return TestClient(app)


def _post(cid, owner, job, sid):
    return _client_round2(cid, owner).post(f"/api/runtime/probe-jobs/{job}/sandbox-status",
                                    json={"provider_id": P, "sandbox_id": sid,
                                          "state": "creating"})


def test_probe_status_other_credential_403_no_write(_seed):
    _job_round2(JOB_A, CRED_A, "p2r-a")
    r = _post(CRED_B, "p2r-b", JOB_A, "p2r-other")
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "PROBE_JOB_CLAIM_MISMATCH"
    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT COUNT(*) FROM grape_t_cloud_sandboxes WHERE sandbox_id='p2r-other'")
        assert int(c.fetchone()[0]) == 0


def test_probe_status_claimant_200_and_origin(_seed):
    _job_round2(JOB_A, CRED_A, "p2r-a")
    r = _post(CRED_A, "p2r-a", JOB_A, "p2r-own")
    assert r.status_code == 200, r.text
    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT task_id, origin_kind, origin_job_id "
                  "FROM grape_t_cloud_sandboxes WHERE sandbox_id='p2r-own'")
        row = c.fetchone()
    assert row and row[0] == "" and row[1] == "probe" and row[2] == JOB_A


def test_probe_status_legacy_claimed_by_compat(_seed):
    _job_round2(JOB_LEGACY, 0, "p2r-b")
    r = _post(CRED_B, "p2r-b", JOB_LEGACY, "p2r-legacy")
    assert r.status_code == 200, r.text


def test_expire_failed_and_cache_evicted(monkeypatch, _seed):
    old = NOW - timedelta(hours=2)
    _job_round2("p2r-expire", CRED_A, "p2r-a", started=old)
    rr._clear_probe_job_context_cache()
    monkeypatch.setattr(mg, "sandbox_probe_job_context",
                        lambda jid: {"provider_id": P, "status": "running"})
    assert rr._probe_job_context("p2r-expire")
    monkeypatch.setenv("PROBE_RUNNING_TIMEOUT_SEC", "60")
    monkeypatch.setenv("PROBE_QUEUE_TIMEOUT_SEC", "30")
    gw._expire_stale_probe_jobs(P)
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id='p2r-expire'")
        assert c.fetchone()[0] == "failed"
    assert "p2r-expire" not in rr._probe_job_context.__globals__["_probe_job_ctx_cache"]
    r = _post(CRED_A, "p2r-a", "p2r-expire", "p2r-after-expire")
    assert r.status_code == 409


def test_recover_failed_and_cache_evicted(monkeypatch, _seed):
    old = NOW - timedelta(hours=2)
    _job_round2("p2r-recover", CRED_A, "p2r-a", started=old)
    rr._clear_probe_job_context_cache()
    monkeypatch.setattr(mg, "sandbox_probe_job_context",
                        lambda jid: {"provider_id": P, "status": "running"})
    assert rr._probe_job_context("p2r-recover")
    gw._recover_stale_probe_jobs(P)
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id='p2r-recover'")
        assert c.fetchone()[0] == "failed"
    assert "p2r-recover" not in rr._probe_job_context.__globals__["_probe_job_ctx_cache"]


def test_mgmt_probe_executor_path_removed(_seed):
    """mgmt 代执行 Probe 的入口已删除（§10.23）：不存在 admin_probe_template。"""
    assert not hasattr(gw, "admin_probe_template")
    assert not hasattr(gw, "_run_probe_job")
    assert not hasattr(gw, "_start_next_probe_job")


def test_terminal_purge_and_probe_job_retention(_seed):
    from src.kernel.sandbox_states import TERMINAL_SANDBOX_STATES
    assert "setup_failed" in TERMINAL_SANDBOX_STATES
    old = (NOW - timedelta(days=100)).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id LIKE 'p2r-old%'")
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, status, created_by, created_at, "
                  "updated_at, finished_at, job_type) VALUES (?,?,?,?,?,?,?,?,?)",
                  ("p2r-old-failed", P, "", "failed", "a", old, old, old, "probe"))
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, status, created_by, created_at, "
                  "updated_at, job_type) VALUES (?,?,?,?,?,?,?,?)",
                  ("p2r-old-active", P, "", "queued", "a", old, old, "probe"))
    dry = rpub.admin_purge_probe_jobs(retention_days=90, dry_run=True)
    assert dry["would_delete"] >= 1 and dry["deleted"] == 0
    real = rpub.admin_purge_probe_jobs(retention_days=90, dry_run=False)
    assert real["deleted"] >= 1
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                  "WHERE id='p2r-old-active'")
        assert int(c.fetchone()[0]) == 1, "活跃 queued job 不得被清理"


def test_origin_backfill_batched_filters_probe_and_idempotent(_seed):
    from src.domains.runtime.migrations.sandbox_origin_backfill_batched import (
        backfill_sandbox_origin_batched)
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id LIKE 'p2r-mig-%'")
        for sid, tid in (("p2r-mig-task", "t_real"), ("p2r-mig-probe", "probe:job-1")):
            c.execute("INSERT INTO grape_t_cloud_sandboxes "
                      "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, "
                      "created_at, last_refresh_at, task_id, origin_kind, origin_job_id) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (sid, "", "", sid, "devbox", P, "running", NOW.isoformat(),
                       NOW.isoformat(), tid, "unknown", ""))
    backfill_sandbox_origin_batched()
    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT sandbox_id, origin_kind, origin_job_id FROM grape_t_cloud_sandboxes "
                  "WHERE sandbox_id LIKE 'p2r-mig-%' ORDER BY sandbox_id")
        rows = {r[0]: (r[1], r[2]) for r in c.fetchall()}
    assert rows["p2r-mig-task"] == ("task", "t_real")
    assert rows["p2r-mig-probe"] == ("unknown", "")
    assert backfill_sandbox_origin_batched() == 0


def test_mgmt_check_template_is_worker_only(_seed):
    """模板校验（create_sandbox + kill）不再是 mgmt 直连，统一入队 check_template。"""
    import inspect

    import src.domains.mgmt.job_submission as _js
    import src.domains.mgmt.routes.settings as _st
    src = inspect.getsource(_st.check_sandbox_template)
    assert "submit_worker_job" in src
    assert _js.job_policy("check_template").guard_error_code == "NO_TEMPLATE_CHECK_EXECUTOR"
    assert not hasattr(_st, "_do_check_template")
    assert "create_sandbox(" not in src
