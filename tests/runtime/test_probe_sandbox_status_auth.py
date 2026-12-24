"""Probe sandbox-status 授权（2026-12-19 架构修正）：Probe 不是 Task。

缺陷现场：``/tasks/probe:<job_id>/sandbox-status`` 用前缀特判把探针塞进任务端点，
既绕过 task 授权，也让任何知道 probe job id 的 worker token 能写该 job 的台账行；
``body.provider_id`` 可空、可与 job 无关。本文件锁定服务端权威：

1. 新路由 ``POST /api/runtime/probe-jobs/{job_id}/sandbox-status``（rta credential）：
   - credential A（provider A）上报 provider B 的 job → 403，且不写台账；
   - 本 provider 的 job → 200，provider/template/name 由 job 派生（body 空值不信任）；
   - body.provider_id 与 job 不一致 → 403；
   - 未知 job → 404；job 状态非 running/succeeded → 409；权威读失败 → 拒绝（fail-closed）；
   - killed 上报同样授权（且只终止该 provider 的行）。
2. 旧任务路由：
   - ``probe:`` 前缀 → 410 USE_PROBE_ENDPOINT（旧 Worker 得到明确错误，不静默越权）；
   - 普通 task + 非绑定 provider → 403；
   - 普通 task + 空 provider → 兼容 200（本地/非云任务）。
3. 台账：新 Probe 行 task_id 为空，origin_kind=probe + origin_job_id=job_id。
"""
import contextlib
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.domains.runtime.routes import runtime as rt

PROVIDER_A = "prov-a"
PROVIDER_B = "prov-b"
CRED_A = 11
CRED_B = 12


def _ledger_conn():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE grape_t_cloud_sandboxes (id TEXT, issue_id TEXT, repo_key TEXT, "
        "sandbox_id TEXT, provider TEXT, provider_id TEXT, state TEXT, created_at TEXT, "
        "last_refresh_at TEXT, agent_installed INTEGER, task_id TEXT, created_by INTEGER, "
        "template_id TEXT, template_name TEXT, engine_type TEXT, last_error TEXT, "
        "desired_state TEXT, observed_at TEXT, worker_id TEXT, generation INTEGER DEFAULT 0, "
        "origin_kind TEXT, origin_job_id TEXT, "
        "UNIQUE(sandbox_id))")
    return conn


class _FakeDb:
    def __init__(self, conn):
        self.conn = conn

    def cursor(self):
        return self.conn.cursor()

    def commit(self):
        self.conn.commit()


@pytest.fixture(autouse=True)
def _clear_job_ctx_cache():
    """job 身份是 60s 进程级缓存；用例之间不得互相污染。"""
    rt._clear_probe_job_context_cache()
    yield
    rt._clear_probe_job_context_cache()


@pytest.fixture
def ledger(monkeypatch):
    conn = _ledger_conn()
    monkeypatch.setattr(rt, "db", _FakeDb(conn))
    monkeypatch.setattr(rt, "db_lock", contextlib.nullcontext())
    # 归属补写/生命周期采集与授权无关，统一置空避免跨域副作用。
    monkeypatch.setattr(rt, "_schedule_probe_origin_fill", lambda *a, **k: None)
    monkeypatch.setattr(rt, "_record_lifecycle_event_safely", lambda *a, **k: None)
    return conn


@pytest.fixture(autouse=True)
def _task_rows(monkeypatch):
    # P0-1 后 task 访问走真实 runtime 库；本文件只测 probe/台账契约，
    # task 行存在性用最小桩（真实 SQL 由 tests/runtime/test_p0_task_access.py 覆盖）。
    import src.domains.runtime.routes.runtime as _rt
    monkeypatch.setattr(_rt, "_get_task_row", lambda tid: (1, ""))


def _cred(cid=CRED_A):
    return rt.CredentialContext(id=cid, scope="global", owner_name="",
                                owner_id="", repo_key="")


def _client(cred):
    app = FastAPI()
    app.include_router(rt.router)
    app.dependency_overrides[rt._require_credential_ctx] = lambda: cred
    return TestClient(app, raise_server_exceptions=False)


def _wire_authority(monkeypatch, *, jobs=None, providers=None, fail=False):
    """Patch the mgmt public contract (the real cross-domain seam)."""
    import src.domains.mgmt.public as mg

    if fail:
        def _boom(_jid):
            raise RuntimeError("mgmt probe job read timeout")
        monkeypatch.setattr(mg, "sandbox_probe_job_context", _boom)
    else:
        jobs = jobs or {}
        monkeypatch.setattr(mg, "sandbox_probe_job_context",
                            lambda jid: dict(jobs.get(str(jid), {})))
    jobs = jobs or {}
    providers = providers or {}
    monkeypatch.setattr(mg, "sandbox_provider_ids_by_credential",
                        lambda cid: list(providers.get(int(cid), [])))
    # P2-4 后写路径回源 sandbox_probe_job_provider / 身份校验；本文件聚焦 provider/
    # 模板/终态契约，身份矩阵由 tests/api/test_p2_probe_identity.py 覆盖，这里提供同一 jobs 映射。
    monkeypatch.setattr(
        mg, "sandbox_probe_job_provider",
        lambda jid: ({**dict(jobs.get(str(jid), {})), "claimed_by": "",
                      "claim_credential_id": 0} if jobs.get(str(jid)) else {}))
    import src.domains.runtime.routes.runtime as _rt2
    monkeypatch.setattr(_rt2, "_probe_claim_identity_matches",
                        lambda job, cid, wn: True)
    # P0-1 后 task 访问走真实 runtime 库；本文件只测 probe/台账契约，
    # task 行存在性用最小桩（真实 SQL 访问由 test_p0_task_access.py 覆盖）。
    import src.domains.runtime.routes.runtime as _rt
    monkeypatch.setattr(_rt, "_get_task_row", lambda tid: (1, ""))


def _job(provider=PROVIDER_A, status="running", template_ref="tpl-a", name="Template A"):
    return {"provider_id": provider, "template_ref": template_ref,
            "template_name": name, "template_db_id": "tpl-db", "status": status}


def _count(conn):
    return conn.execute("SELECT COUNT(*) FROM grape_t_cloud_sandboxes").fetchone()[0]


def _row(conn, sid):
    return conn.execute(
        "SELECT provider_id, task_id, origin_kind, origin_job_id, template_id, state "
        "FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sid,)).fetchone()


def _post(client, path, **body):
    payload = {"sandbox_id": "s1", "state": "creating", "provider": "cubesandbox"}
    payload.update(body)
    return client.post(path, json=payload)


# ---------------------------------------------------------------------------
# 1. Probe 路由授权
# ---------------------------------------------------------------------------

def test_probe_status_cross_provider_denied_and_no_row(ledger, monkeypatch):
    """credential A（provider A）上报 provider B 的 job：403 且不写行。"""
    _wire_authority(monkeypatch, jobs={"job-b": _job(provider=PROVIDER_B)},
                    providers={CRED_A: [PROVIDER_A]})
    client = _client(_cred(CRED_A))
    r = _post(client, "/api/runtime/probe-jobs/job-b/sandbox-status",
              provider_id=PROVIDER_B)
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "PROVIDER_NOT_BOUND"
    assert _count(ledger) == 0


def test_probe_status_own_provider_ok_derives_from_job(ledger, monkeypatch):
    """provider A 的 job：200；provider/template 从 job 派生，台账无假 task_id。"""
    _wire_authority(monkeypatch, jobs={"job-a": _job()}, providers={CRED_A: [PROVIDER_A]})
    client = _client(_cred(CRED_A))
    # body.provider_id 留空、template_id 伪造：服务端必须用 job 的值。
    r = _post(client, "/api/runtime/probe-jobs/job-a/sandbox-status",
              provider_id="", template_id="evil-tpl", issue_id=999, repo_key="evil/repo")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok" and body["applied"] is True
    row = _row(ledger, "s1")
    assert row[0] == PROVIDER_A, "provider 必须由 job 派生"
    assert row[1] == "", "Probe 台账不得再写假 task_id"
    assert row[2] == "probe" and row[3] == "job-a"
    assert row[4] == "tpl-a", "template 必须由 job 派生"
    assert ledger.execute("SELECT issue_id, repo_key, created_by "
                          "FROM grape_t_cloud_sandboxes WHERE sandbox_id='s1'").fetchone() \
        == ("", "", 0)


def test_probe_status_body_provider_mismatch_denied(ledger, monkeypatch):
    _wire_authority(monkeypatch, jobs={"job-a": _job()},
                    providers={CRED_A: [PROVIDER_A, "prov-x"]})
    client = _client(_cred(CRED_A))
    r = _post(client, "/api/runtime/probe-jobs/job-a/sandbox-status",
              provider_id="prov-x")
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "PROBE_PROVIDER_MISMATCH"
    assert _count(ledger) == 0


def test_probe_status_unknown_job_denied(ledger, monkeypatch):
    _wire_authority(monkeypatch, jobs={}, providers={CRED_A: [PROVIDER_A]})
    client = _client(_cred(CRED_A))
    r = _post(client, "/api/runtime/probe-jobs/missing/sandbox-status", provider_id="")
    assert r.status_code == 404
    assert r.json()["detail"]["error_code"] == "PROBE_JOB_NOT_FOUND"
    assert _count(ledger) == 0


def test_probe_status_lookup_failure_fails_closed(ledger, monkeypatch):
    """mgmt 权威读异常 → 拒绝（不 fail-open），且不写台账。"""
    _wire_authority(monkeypatch, fail=True, providers={CRED_A: [PROVIDER_A]})
    client = _client(_cred(CRED_A))
    r = _post(client, "/api/runtime/probe-jobs/job-a/sandbox-status", provider_id=PROVIDER_A)
    assert r.status_code == 404
    assert _count(ledger) == 0


@pytest.mark.parametrize("status", ["queued", "failed", "cancelled"])
def test_probe_status_terminal_or_unclaimed_job_denied(ledger, monkeypatch, status):
    _wire_authority(monkeypatch, jobs={"job-a": _job(status=status)},
                    providers={CRED_A: [PROVIDER_A]})
    client = _client(_cred(CRED_A))
    r = _post(client, "/api/runtime/probe-jobs/job-a/sandbox-status", provider_id="")
    assert r.status_code == 409
    assert r.json()["detail"]["error_code"] == "PROBE_JOB_NOT_ACTIVE"
    assert _count(ledger) == 0


def test_probe_status_succeeded_job_rejects_late_writes(ledger, monkeypatch):
    """[P2-2] job 进入 succeeded 终态后，不得再接受 sandbox-status 写入。"""
    _wire_authority(monkeypatch, jobs={"job-a": _job(status="succeeded")},
                    providers={CRED_A: [PROVIDER_A]})
    client = _client(_cred(CRED_A))
    r = _post(client, "/api/runtime/probe-jobs/job-a/sandbox-status",
              provider_id=PROVIDER_A)
    assert r.status_code == 409
    assert r.json()["detail"]["error_code"] == "PROBE_JOB_NOT_ACTIVE"
    assert _count(ledger) == 0


# ---------------------------------------------------------------------------
# 2. killed 上报授权（P0 语义不回归）
# ---------------------------------------------------------------------------

def _seed_running(conn, sid="s-kill", provider=PROVIDER_A):
    conn.execute(
        "INSERT INTO grape_t_cloud_sandboxes (id, sandbox_id, provider_id, state, task_id, "
        "created_at, last_refresh_at, generation) VALUES ('row1', ?, ?, 'running', '', "
        "'2026-12-19T00:00:00+00:00', '2026-12-19T00:00:00+00:00', 3)", (sid, provider))
    conn.commit()


def test_probe_killed_authorized_same_provider(ledger, monkeypatch):
    _wire_authority(monkeypatch, jobs={"job-a": _job()}, providers={CRED_A: [PROVIDER_A]})
    _seed_running(ledger)
    client = _client(_cred(CRED_A))
    r = _post(client, "/api/runtime/probe-jobs/job-a/sandbox-status",
              sandbox_id="s-kill", state="killed", provider_id=PROVIDER_A, generation=2)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok" and body["applied"] is True
    assert ledger.execute("SELECT state FROM grape_t_cloud_sandboxes "
                          "WHERE sandbox_id='s-kill'").fetchone()[0] == "killed"


def test_probe_killed_cross_provider_denied(ledger, monkeypatch):
    """provider B 行不能被 provider A 的 job 终止。"""
    _wire_authority(monkeypatch, jobs={"job-a": _job()}, providers={CRED_A: [PROVIDER_A]})
    _seed_running(ledger, provider=PROVIDER_B)
    client = _client(_cred(CRED_A))
    r = _post(client, "/api/runtime/probe-jobs/job-a/sandbox-status",
              sandbox_id="s-kill", state="killed", provider_id="")
    # P1-3：跨 provider 的 sandbox 行直接 403，不再伪装成 200 applied=false。
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "SANDBOX_PROVIDER_MISMATCH"
    assert ledger.execute("SELECT state FROM grape_t_cloud_sandboxes "
                          "WHERE sandbox_id='s-kill'").fetchone()[0] == "running"


def test_probe_status_stamps_origin_on_observed_adopted_row(ledger, monkeypatch):
    """observe 先收养的行（origin unknown）也由 probe 状态上报补上服务端归属。"""
    _wire_authority(monkeypatch, jobs={"job-a": _job()}, providers={CRED_A: [PROVIDER_A]})
    ledger.execute(
        "INSERT INTO grape_t_cloud_sandboxes (id, sandbox_id, provider_id, state, task_id, "
        "created_at, last_refresh_at, origin_kind, origin_job_id) VALUES ('row0', 's-adopt', "
        "?, 'running', '', '2026-12-19T00:00:00+00:00', '2026-12-19T00:00:00+00:00', "
        "'unknown', '')", (PROVIDER_A,))
    ledger.commit()
    client = _client(_cred(CRED_A))
    r = _post(client, "/api/runtime/probe-jobs/job-a/sandbox-status",
              sandbox_id="s-adopt", state="running", provider_id="")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    row = _row(ledger, "s-adopt")
    assert row[1] == "" and row[2] == "probe" and row[3] == "job-a"


def test_observed_endpoint_drops_probe_prefixed_task_id(ledger):
    """旧 Worker 的 observed 通道不得把 probe:<job> 当 task 身份写回台账。"""
    body = rt.SandboxObservedBody(
        provider_id=PROVIDER_A, sandbox_id="s-obs", state="running",
        task_id="probe:job-legacy", template_id="tpl-a", template_name="Template A",
        generation=1)
    assert rt._apply_sandbox_observed(body, None, "credential:11") is True
    row = _row(ledger, "s-obs")
    assert row[1] == "", "probe: 前缀的假 task_id 不得入库"


# ---------------------------------------------------------------------------
# 3. 旧任务路由：前缀拒绝 + provider 绑定 + 空 provider 兼容
# ---------------------------------------------------------------------------

def test_task_route_rejects_probe_prefix(ledger, monkeypatch):
    _wire_authority(monkeypatch, jobs={"job-a": _job()}, providers={CRED_A: [PROVIDER_A]})
    client = _client(_cred(CRED_A))
    r = _post(client, "/api/runtime/tasks/probe:job-a/sandbox-status", provider_id=PROVIDER_A)
    assert r.status_code == 410
    assert r.json()["detail"]["error_code"] == "USE_PROBE_ENDPOINT"
    assert _count(ledger) == 0, "旧前缀路径不得再写台账（即使 provider 合法）"


def test_task_status_non_bound_provider_denied(ledger, monkeypatch):
    _wire_authority(monkeypatch, providers={CRED_A: [PROVIDER_A]})
    client = _client(_cred(CRED_A))
    r = _post(client, "/api/runtime/tasks/t-legit/sandbox-status",
              provider_id=PROVIDER_B)
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "PROVIDER_NOT_BOUND"
    assert _count(ledger) == 0


def test_task_status_empty_provider_stays_compatible(ledger, monkeypatch):
    """本地/非云任务 provider_id 为空：保持旧行为，不查绑定表。"""
    import src.domains.mgmt.public as mg

    def _boom(_cid):
        raise AssertionError("空 provider 不应触发绑定表读取")
    monkeypatch.setattr(mg, "sandbox_provider_ids_by_credential", _boom)
    client = _client(_cred(CRED_A))
    r = _post(client, "/api/runtime/tasks/t-legit/sandbox-status", provider_id="")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"
    row = _row(ledger, "s1")
    assert row[0] == "" and row[1] == "t-legit" and row[2] == "task"


# ---------------------------------------------------------------------------
# 4. job 身份短缓存：只缓存可写状态，不加负缓存
# ---------------------------------------------------------------------------

def test_probe_job_context_cache_hits_for_active_job(monkeypatch):
    calls = []

    def _ctx(jid):
        calls.append(jid)
        return {"provider_id": PROVIDER_A, "status": "running",
                "template_ref": "tpl-a", "template_name": "A"}
    import src.domains.mgmt.public as mg
    monkeypatch.setattr(mg, "sandbox_probe_job_context", _ctx)
    rt._clear_probe_job_context_cache()
    assert rt._probe_job_context("job-cache")["provider_id"] == PROVIDER_A
    assert rt._probe_job_context("job-cache")["provider_id"] == PROVIDER_A
    assert calls == ["job-cache"], "60s 内同一 job 不应重复跨域读"


def test_probe_job_context_not_negative_cached(monkeypatch):
    calls = []

    def _ctx(jid):
        calls.append(jid)
        return {"provider_id": PROVIDER_A, "status": "queued"}
    import src.domains.mgmt.public as mg
    monkeypatch.setattr(mg, "sandbox_probe_job_context", _ctx)
    rt._clear_probe_job_context_cache()
    rt._probe_job_context("job-q")
    rt._probe_job_context("job-q")
    assert len(calls) == 2, "不可写状态不得缓存，避免污染随后 claim 的合法 Worker"