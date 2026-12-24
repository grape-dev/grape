"""P1 2026-12-19：claim / recover-orphans / cancel / converge 归属校验。

并入 p1_sandbox_provider_scope（沙箱台账 provider 作用域 + 权威归属派生）与
p1_provider_report（template_engines 路径 UnboundLocal 回归）。"""
import contextlib
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.domains.runtime.routes import runtime as rr

# 合并导入（来自并入的同族测试文件）
from fastapi import FastAPI

from fastapi.testclient import TestClient

from src.domains.runtime.routes import runtime as rt

from src.kernel import db_registry

from src.kernel.session_manager import db, db_lock



class _FakeDb:
    def __init__(self, conn):
        self.conn = conn

    def cursor(self):
        return self.conn.cursor()

    def commit(self):
        self.conn.commit()


def _conn():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, credential_id INTEGER)")
    conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, runtime_id INTEGER, "
                 "status TEXT DEFAULT 'running', attempts INTEGER DEFAULT 0, "
                 "event_seq TEXT, started_at TEXT, created_at TEXT, runtime_session_id TEXT, "
                 "pool_tag TEXT, pool_agent_type TEXT, agent_type TEXT)")
    conn.execute("INSERT INTO agent_runtimes VALUES (1, 100)")
    conn.execute("INSERT INTO agent_runtimes VALUES (2, 200)")
    conn.execute("INSERT INTO agent_tasks (id, runtime_id, status) VALUES ('t-owned', 1, 'running')")
    conn.execute("INSERT INTO agent_tasks (id, runtime_id, status) VALUES ('t-victim', 2, 'running')")
    conn.commit()
    return conn


@pytest.fixture
def fake(monkeypatch):
    conn = _conn()
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", _FakeDb(conn))
    monkeypatch.setattr(sm, "db_lock", contextlib.nullcontext())
    # runtime 模块顶层 `from ... import db, db_lock` 已绑定旧对象，必须同时替换。
    monkeypatch.setattr(rr, "db", _FakeDb(conn))
    monkeypatch.setattr(rr, "db_lock", contextlib.nullcontext())
    return conn


def _patch_claim_helpers(monkeypatch):
    monkeypatch.setattr(rr, "_attach_skill_scope_meta", lambda task: None)
    monkeypatch.setattr(rr, "_attach_skill_obs", lambda task: None)
    monkeypatch.setattr(rr, "_request_base_url", lambda request: "")


# ---------------------------------------------------------------------------
# P1-1 claim / claim-by-tag
# ---------------------------------------------------------------------------

def test_claim_rejects_foreign_runtime(fake, monkeypatch):
    _patch_claim_helpers(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        rr._claim_once(1, None, None, 200)
    assert ei.value.status_code == 403


def test_claim_owned_runtime_returns_task(fake, monkeypatch):
    _patch_claim_helpers(monkeypatch)
    monkeypatch.setattr(rr.service, "claim", lambda *a, **k: {"id": "t-owned"})
    out = rr._claim_once(1, None, None, 100)
    assert out["task"]["id"] == "t-owned"


def test_claim_by_tag_rejects_foreign_runtime(fake, monkeypatch):
    _patch_claim_helpers(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        rr._claim_by_tag_impl(1, "all", None, 200)
    assert ei.value.status_code == 403


def test_claim_by_tag_owned_runtime_returns_task(fake, monkeypatch):
    _patch_claim_helpers(monkeypatch)
    monkeypatch.setattr(rr.service, "claim_by_tag", lambda *a, **k: {"id": "t-owned"})
    out = rr._claim_by_tag_impl(1, "all", None, 100)
    assert out["task"]["id"] == "t-owned"


# ---------------------------------------------------------------------------
# P1-2 recover-orphans
# ---------------------------------------------------------------------------

def test_recover_orphans_rejects_foreign_runtime(fake):
    with pytest.raises(HTTPException) as ei:
        rr.runtime_recover_orphans(1, None, 200)
    assert ei.value.status_code == 403


def test_owned_active_task_ids_scopes_whitelist(fake):
    with contextlib.closing(fake.cursor()) as c:
        assert rr._owned_active_task_ids(c, 1, ["t-owned", "t-victim"]) == {"t-owned"}
        assert rr._owned_active_task_ids(c, 1, []) == set()
        assert rr._owned_active_task_ids(c, 1, ["missing"]) == set()


# ---------------------------------------------------------------------------
# P1-5 cancel / converge
# ---------------------------------------------------------------------------

def _deny(*_a, **_k):
    raise HTTPException(status_code=404, detail="not found")


def test_cancel_denied_when_task_not_visible(fake, monkeypatch):
    import src.domains.runtime.task_access as ta
    monkeypatch.setattr(ta, "ensure_task_user_access", _deny)
    called = []
    monkeypatch.setattr(rr.service, "cancel_task", lambda tid: called.append(tid))
    with pytest.raises(HTTPException) as ei:
        rr.cancel_task("t-victim", {"id": "u-attacker", "username": "attacker"})
    assert ei.value.status_code == 404
    assert called == [], "未授权 cancel 不得触碰任务"


def test_cancel_allowed_for_visible_task(fake, monkeypatch):
    import src.domains.runtime.task_access as ta
    monkeypatch.setattr(ta, "ensure_task_user_access", lambda *a, **k: None)
    called = []
    monkeypatch.setattr(rr.service, "get_task", lambda tid: {"id": tid, "event_type": ""})
    monkeypatch.setattr(rr.service, "cancel_task", lambda tid: called.append(tid))
    out = rr.cancel_task("t-owned", {"id": "u-owner"})
    assert called == ["t-owned"] and out["status"] == "cancelled"


def test_converge_denied_when_task_not_visible(fake, monkeypatch):
    import src.domains.runtime.task_access as ta
    monkeypatch.setattr(ta, "ensure_task_user_access", _deny)
    called = []
    monkeypatch.setattr(rr.service, "converge_event_to_task", lambda tid: called.append(tid))
    with pytest.raises(HTTPException) as ei:
        rr.converge_event("t-victim", {"id": "u-attacker"})
    assert ei.value.status_code == 404
    assert called == []


def test_converge_allowed_for_visible_task(fake, monkeypatch):
    import src.domains.runtime.task_access as ta
    monkeypatch.setattr(ta, "ensure_task_user_access", lambda *a, **k: None)
    called = []
    monkeypatch.setattr(rr.service, "get_task", lambda tid: {"id": tid, "event_type": "", "event_seq": ""})
    monkeypatch.setattr(rr.service, "converge_event_to_task",
                        lambda tid: (called.append(tid), {"status": "ok"})[1])
    out = rr.converge_event("t-owned", {"id": "u-owner"})
    assert called == ["t-owned"] and out["status"] == "ok"


# ----------------------------------------------------------------------------
# 合并自 tests/runtime/test_p1_sandbox_provider_scope.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

CRED_A = 11


CRED_B = 12


PROV_A = "prov-a"


PROV_B = "prov-b"


def _conn_scope():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE grape_t_cloud_sandboxes (id TEXT, issue_id TEXT, repo_key TEXT, "
        "sandbox_id TEXT, provider TEXT, provider_id TEXT, state TEXT, created_at TEXT, "
        "last_refresh_at TEXT, agent_installed INTEGER, task_id TEXT, created_by INTEGER, "
        "template_id TEXT, template_name TEXT, engine_type TEXT, last_error TEXT, "
        "desired_state TEXT, observed_at TEXT, worker_id TEXT, generation INTEGER DEFAULT 0, "
        "origin_kind TEXT, origin_job_id TEXT, UNIQUE(sandbox_id))")
    conn.execute("CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, credential_id INTEGER, provider_id TEXT)")
    conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, runtime_id INTEGER, "
                 "user_id INTEGER DEFAULT 0, issue_id TEXT, repo_key TEXT)")
    conn.execute("INSERT INTO agent_runtimes VALUES (1, 11, ?)", (PROV_A,))
    conn.execute("INSERT INTO agent_runtimes VALUES (2, 12, ?)", (PROV_B,))
    conn.execute("INSERT INTO agent_tasks VALUES ('t-a', 1, 0, 'issue-a', 'gitcode:o/r-a')")
    conn.execute("INSERT INTO agent_tasks VALUES ('t-b', 2, 0, 'issue-b', 'gitcode:o/r-b')")
    conn.execute(
        "INSERT INTO grape_t_cloud_sandboxes (id, sandbox_id, provider_id, state, task_id, "
        "created_at, last_refresh_at) VALUES ('row-a', 's-a', ?, 'running', 't-a', "
        "'2026-12-19T00:00:00+00:00', '2026-12-19T00:00:00+00:00')", (PROV_A,))
    conn.execute(
        "INSERT INTO grape_t_cloud_sandboxes (id, sandbox_id, provider_id, state, task_id, "
        "issue_id, repo_key, created_at, last_refresh_at) VALUES ('row-b', 's-b', ?, "
        "'running', 't-b', '', '', '2026-12-19T00:00:00+00:00', "
        "'2026-12-19T00:00:00+00:00')", (PROV_B,))
    conn.commit()
    return conn


class _Db:
    def __init__(self, conn):
        self.conn = conn

    def cursor(self):
        return self.conn.cursor()

    def commit(self):
        self.conn.commit()


@pytest.fixture
def env(monkeypatch):
    conn = _conn_scope()
    monkeypatch.setattr(rt, "db", _Db(conn))
    monkeypatch.setattr(rt, "db_lock", contextlib.nullcontext())
    monkeypatch.setattr(rt, "_record_lifecycle_event_safely", lambda *a, **k: None)
    monkeypatch.setattr(rt, "_schedule_probe_origin_fill", lambda *a, **k: None)
    monkeypatch.setattr(rt, "_credential_provider_ids",
                        lambda cred: {PROV_A} if int(cred.id) == CRED_A else {PROV_B})
    # P0-1 后 task 访问走真实 runtime 库；本文件用内存 fake DB 测台账契约，
    # 这里只给已存在的 t-a/t-b 提供归属桩（真实 SQL 由 test_p0_task_access.py 覆盖）。
    from fastapi import HTTPException as _HE

    def _fake_task_row(tid):
        if str(tid) not in ("t-a", "t-b"):
            raise _HE(status_code=404, detail={"code": 404, "error_code": "TASK_NOT_FOUND"})
        return (1, "gitcode:o/r-a" if str(tid) == "t-a" else "gitcode:o/r-b")
    monkeypatch.setattr(rt, "_get_task_row", _fake_task_row)
    import src.domains.mgmt.public as mg
    monkeypatch.setattr(mg, "sandbox_provider_ids_by_credential",
                        lambda cid: [PROV_A] if int(cid) == CRED_A else [PROV_B])

    def _client(cred):
        app = FastAPI()
        app.include_router(rt.router)
        app.dependency_overrides[rt._require_credential_ctx] = lambda: cred
        return TestClient(app, raise_server_exceptions=True)

    def _cred(cid):
        return rt.CredentialContext(id=cid, scope="global", owner_name="", owner_id="",
                                    repo_key="")
    return conn, _client, _cred


def _row(conn, sid):
    return conn.execute(
        "SELECT provider_id, state, task_id, issue_id, repo_key "
        "FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sid,)).fetchone()


def test_task_status_cross_provider_sandbox_denied(env):
    conn, client, cred = env
    client = client(cred(CRED_A))
    r = client.post("/api/runtime/tasks/t-a/sandbox-status", json={
        "sandbox_id": "s-b", "state": "running", "provider": "cubesandbox"})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "SANDBOX_PROVIDER_MISMATCH"
    assert _row(conn, "s-b") == (PROV_B, "running", "t-b", "", "")


def test_task_status_derived_provider_and_issue_repo(env):
    conn, client, cred = env
    client = client(cred(CRED_A))
    r = client.post("/api/runtime/tasks/t-a/sandbox-status", json={
        "sandbox_id": "s-a-new", "state": "running", "provider": "cubesandbox",
        "issue_id": "evil-issue", "repo_key": "evil/r"})
    assert r.status_code == 200, r.text
    row = _row(conn, "s-a-new")
    assert row is not None, "同 provider 的合法上报必须落库"
    assert row[0] == PROV_A, "provider 必须由 task runtime 派生"
    assert row[3] == "issue-a" and row[4] == "gitcode:o/r-a", "issue/repo 禁止 body 直写"


def test_task_status_body_provider_conflict_denied(env):
    conn, client, cred = env
    client = client(cred(CRED_A))
    r = client.post("/api/runtime/tasks/t-a/sandbox-status", json={
        "sandbox_id": "s-a", "state": "running", "provider": "cubesandbox",
        "provider_id": PROV_B})
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "SANDBOX_PROVIDER_MISMATCH"
    assert _row(conn, "s-a")[0] == PROV_A


def test_task_status_invalid_state_rejected(env):
    conn, client, cred = env
    client = client(cred(CRED_A))
    r = client.post("/api/runtime/tasks/t-a/sandbox-status", json={
        "sandbox_id": "s-a", "state": "bogus", "provider": "cubesandbox"})
    assert r.status_code == 400
    assert r.json()["detail"]["error_code"] == "SANDBOX_STATE_INVALID"


def test_observed_forged_task_denied(env):
    conn, client, cred = env
    client = client(cred(CRED_A))
    r = client.post("/api/runtime/sandbox-instances/observed", json={
        "provider_id": PROV_A, "sandbox_id": "s-new", "state": "running",
        "task_id": "t-b"})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "SANDBOX_PROVIDER_MISMATCH"
    assert _row(conn, "s-new") is None


def test_observed_cross_provider_row_denied(env):
    conn, client, cred = env
    client = client(cred(CRED_A))
    r = client.post("/api/runtime/sandbox-instances/observed", json={
        "provider_id": PROV_A, "sandbox_id": "s-b", "state": "running",
        "task_id": "t-a"})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "SANDBOX_PROVIDER_MISMATCH"
    assert _row(conn, "s-b")[0] == PROV_B and _row(conn, "s-b")[1] == "running"

# ----------------------------------------------------------------------------
# 合并自 tests/runtime/test_p1_provider_report.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

CRED_ID = 9911


PID = "p1r-provider"


OWNER = "p1r-owner"


class _Req:
    class _C:
        host = "127.0.0.1"
    client = _C()
    headers = {}


@pytest.fixture()
def _seed():
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (CRED_ID,))
        c.execute("INSERT INTO runtime_credentials "
                  "(id, token_hash, name, scope, owner_name, status) "
                  "VALUES (?,?,?,?,?,?)",
                  (CRED_ID, "hash-p1r", "p1r-cred", "user", OWNER, "active"))
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID,))
        c.execute("INSERT INTO grape_t_sandbox_provider_config "
                  "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                  "max_sandboxes, updated_by, runtime_credential_id) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (PID, "p1r", "devbox", "", "", "{}", 1, 10, OWNER, CRED_ID))
    yield
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID,))
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (CRED_ID,))


def test_report_with_template_engines_does_not_unbound(monkeypatch, _seed):
    # 单库测试：mgmt public 走 domain cursor；用 session 库提供同一 DB 连接。
    class _Cur:
        """mgmt public 的 SQL 用 %s（MySQL 口径）；sqlite 测试库转成 ?。"""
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
    monkeypatch.setattr(db_registry, "cursor", _mgmt_cursor)

    body = rr.SandboxProviderReportBody(
        platform="devbox", endpoint="", api_key="", templates=[],
        template_engines=[{"engines": [{"engine": "opencode"}]}])
    out = rr.sandbox_provider_report(body, request=_Req(), credential_id=CRED_ID)
    payload = out if isinstance(out, dict) else getattr(out, "body", {})
    assert str(payload.get("provider_id") or PID) == PID
