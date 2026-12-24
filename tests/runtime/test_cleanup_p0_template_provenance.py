"""P1 2026-12-19：模板为空写入根因（observe 收养 / probe 回填）。

并入 cleanup_p0_worker_jobs：maintenance job（cleanup/health）过期回收、无 Worker 不投递。"""
import contextlib
import sqlite3

import pytest
from fastapi import HTTPException

from src.domains.runtime.engine import sandbox_template_backfill as bf
from src.domains.runtime.routes import runtime as rt
from src.domains.mgmt.admin import global_workers_routes as gw
import src.kernel.session_manager as sm

# 合并导入（来自并入的同族测试文件）
from datetime import datetime, timedelta, timezone

import src.domains.mgmt.public as mgmt_public



def _sandbox_conn():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE grape_t_cloud_sandboxes (id TEXT, issue_id TEXT, repo_key TEXT, "
        "sandbox_id TEXT, provider TEXT, provider_id TEXT, state TEXT, created_at TEXT, "
        "last_refresh_at TEXT, agent_installed INTEGER, task_id TEXT, created_by INTEGER, "
        "template_id TEXT, template_name TEXT, engine_type TEXT, last_error TEXT, "
        "desired_state TEXT, observed_at TEXT, worker_id TEXT, generation INTEGER DEFAULT 0, "
        "origin_kind TEXT, origin_job_id TEXT, "
        "UNIQUE(sandbox_id))")
    return conn


def _wire(monkeypatch, conn):
    class _FakeDb:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    # 端点内直接引用 runtime 模块级 db/db_lock；函数内 import 的路径引用 session_manager。
    monkeypatch.setattr(rt, "db", _FakeDb())
    monkeypatch.setattr(rt, "db_lock", contextlib.nullcontext())
    monkeypatch.setattr(sm, "db", _FakeDb())
    monkeypatch.setattr(sm, "db_lock", contextlib.nullcontext())
    # [P0-1 2026-12-19 fail-closed] 任务归属改为回源 runtime 属主库（db_registry），
    # 本文件的内存库只有沙箱台账、没有 agent_tasks → _get_task_row 会 503。这里打
    # 最小归属桩：任务存在且归当前凭据可见（与 test_issue_4447 同口径）。
    monkeypatch.setattr(rt, "_get_task_row", lambda tid: ("1", ""))


def _patch_probe_job(monkeypatch, provider_id="p1", template_ref=""):
    """[D/P2-5 fail-closed] probe 写路径每次回源 mgmt 契约取 job 身份与 claim 归属。

    单库测试拓扑没有 mgmt DSN，直接读 grape_t_sandbox_worker_jobs 会 404；用契约桩
    模拟「running 且已被本凭据认领的 job」，保留被测的落库/守卫语义。
    """
    import src.domains.contracts.sandbox_control as sc
    monkeypatch.setattr(sc, "sandbox_probe_job_context", lambda jid: {
        "provider_id": provider_id, "template_ref": template_ref,
        "template_name": "", "status": "running", "claimed_by": "",
        "claim_credential_id": 1})
    monkeypatch.setattr(sc, "sandbox_probe_job_provider", lambda jid: {
        "provider_id": provider_id, "template_db_id": "", "claimed_by": "",
        "status": "running", "claim_credential_id": 1})


def _cred():
    return rt.CredentialContext(id=1, scope="global", owner_name="", owner_id="", repo_key="")


def _row(conn, sid):
    return conn.execute(
        "SELECT state, desired_state, template_id, template_name, engine_type, last_error "
        "FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sid,)).fetchone()


def _obs_body(sid, **kw):
    return rt.SandboxObservedBody(provider_id="p1", sandbox_id=sid, state="running",
                                  observed_at="2026-12-19T00:00:00+00:00", **kw)


def test_observe_with_template_writes_template_fields(monkeypatch):
    conn = _sandbox_conn()
    _wire(monkeypatch, conn)

    rt._apply_sandbox_observed(
        _obs_body("s-tpl", template_id="tpl-abc123", template_name="hermes-grape-cli",
                  engine_type="hermes"),
        cred=_cred(), worker_id="credential:1")

    state, desired, tid, tname, eng, err = _row(conn, "s-tpl")
    assert state == "running" and desired == "running"
    assert (tid, tname, eng) == ("tpl-abc123", "hermes-grape-cli", "hermes")
    assert err == ""


def test_observe_without_task_and_template_is_not_normal_running(monkeypatch):
    conn = _sandbox_conn()
    _wire(monkeypatch, conn)

    rt._apply_sandbox_observed(_obs_body("s-orphan"), cred=_cred(), worker_id="credential:1")

    state, desired, tid, _tname, _eng, err = _row(conn, "s-orphan")
    assert state == "lost", "无 task 无模板的收养箱不得作为正常 running"
    assert desired == "lost"
    assert tid == ""
    assert "unattributed observed sandbox" in err


def test_observe_without_template_but_with_task_stays_running(monkeypatch):
    conn = _sandbox_conn()
    _wire(monkeypatch, conn)

    rt._apply_sandbox_observed(_obs_body("s-task", task_id="t_abc123"),
                               cred=_cred(), worker_id="credential:1")

    state, desired, tid, _tname, _eng, err = _row(conn, "s-task")
    assert state == "running" and desired == "running"
    assert tid == "" and err == ""


def _probe_db():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE grape_t_sandbox_templates (id TEXT, provider_id TEXT, template_id TEXT, "
        "probe_status TEXT, source_status TEXT, description TEXT, engines TEXT)")
    conn.execute(
        "CREATE TABLE grape_t_sandbox_worker_jobs (id TEXT, provider_id TEXT, template_db_id TEXT, "
        "template_ref TEXT, status TEXT, created_by TEXT, created_at TEXT, updated_at TEXT, "
        "job_type TEXT, attempt INTEGER DEFAULT 0)")
    return conn


def test_probe_job_without_template_ref_rejected_and_not_created(monkeypatch):
    conn = _probe_db()
    conn.execute("INSERT INTO grape_t_sandbox_templates (id, provider_id, template_id, "
                 "probe_status, source_status, description, engines) "
                 "VALUES ('tpl-db-1','p1','','pending','ready','','[]')")
    conn.commit()
    _wire(monkeypatch, conn)
    monkeypatch.setattr(gw, "_require_global_provider", lambda pid: None)
    monkeypatch.setattr(gw, "_recover_stale_probe_jobs", lambda pid: None)

    with pytest.raises(HTTPException) as ei:
        gw.admin_create_probe_job("p1", "tpl-db-1", None, {"username": "tester"}, None)

    assert ei.value.status_code == 400
    assert ei.value.detail.get("error_code") == "TEMPLATE_REQUIRED"
    assert conn.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs").fetchone()[0] == 0


def test_probe_status_without_template_id_records_setup_failed(monkeypatch):
    conn = _sandbox_conn()
    _wire(monkeypatch, conn)
    monkeypatch.setattr(rt, "_schedule_probe_origin_fill", lambda *a, **k: None)
    monkeypatch.setattr(rt, "_record_lifecycle_event_safely", lambda *a, **k: None)
    # 路由内 `from ... import sandbox_probe_job_context` 发生在调用时：桩契约层，
    # 旧的模块级 _probe_job_context 已不被写路径使用（P2-5 回源 mgmt）。
    _patch_probe_job(monkeypatch, provider_id="p1", template_ref="")
    monkeypatch.setattr(rt, "_credential_provider_ids", lambda cred: {"p1"})

    body = rt.SandboxStatusBody(
        issue_id="", repo_key="", sandbox_id="s-probe", state="running",
        provider="cubesandbox", provider_id="p1", template_id="", template_name="")
    out = rt.runtime_probe_job_sandbox_status("job-1", body, _cred())

    assert out["status"] == "ok"
    state, desired, tid, _tname, _eng, err = _row(conn, "s-probe")
    assert state == "setup_failed", "probe 回填缺 template_id 不得落成正常行"
    assert desired == "setup_failed"
    assert tid == ""
    assert "missing template_id" in err


def test_backfill_unique_prefix_only():
    assert bf.extract_tpl_token("probe-worker-ecs-g-tpl-18ad") == "18ad"
    assert bf.extract_tpl_token("probe-worker-grape-tpl-7b24") == "7b24"
    assert bf.extract_tpl_token("probe-worker-grape") == ""

    tpls = [("tpl-18ad123", "hermes-a"), ("tpl-9ab1", "hermes-b")]
    assert bf.match_unique_template(tpls, "18ad") == ("tpl-18ad123", "hermes-a")
    # 多义与无命中均跳过
    assert bf.match_unique_template([("tpl-18ad1", "a"), ("tpl-18ad2", "b")], "18ad") is None
    assert bf.match_unique_template(tpls, "zzzz") is None


def test_backfill_plan_skips_ambiguous_and_tokenless():
    rows = [
        ("s1", "p1", "probe-worker-ecs-g-tpl-18ad"),
        ("s2", "p1", "probe-worker-ecs-g-tpl-zzzz"),
        ("s3", "p1", "probe-worker-ecs-g"),
        ("s4", "p2", "probe-worker-x-tpl-18ad"),
    ]
    by = {"p1": [("tpl-18ad123", "hermes-a")], "p2": [("tpl-18ad1", "a"), ("tpl-18ad2", "b")]}
    plan, skipped = bf.plan_backfill(rows, by)
    assert plan == [("s1", "tpl-18ad123", "hermes-a")]
    assert {s[0] for s in skipped} == {"s2", "s3", "s4"}


# ----------------------------------------------------------------------------
# 合并自 tests/runtime/test_cleanup_p0_worker_jobs.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

def _job_db():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE grape_t_sandbox_worker_jobs (id TEXT, provider_id TEXT, job_type TEXT, "
        "status TEXT, created_at TEXT, started_at TEXT, updated_at TEXT, finished_at TEXT, "
        "error TEXT)")
    return conn


def _wire_jobs(monkeypatch, conn):
    class _FakeDb:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    monkeypatch.setattr(sm, "db", _FakeDb())
    monkeypatch.setattr(sm, "db_lock", contextlib.nullcontext())


def _iso(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


def test_expire_covers_cleanup_and_health(monkeypatch):
    conn = _job_db()
    _wire_jobs(monkeypatch, conn)
    rows = [
        ("j-old-cleanup", "p1", "cleanup", "queued", _iso(hours=7), "", _iso(hours=7), "", ""),
        ("j-fresh-cleanup", "p1", "cleanup", "queued", _iso(minutes=1), "", _iso(minutes=1), "", ""),
        ("j-old-probe", "p1", "probe", "queued", _iso(hours=7), "", _iso(hours=7), "", ""),
        ("j-running-health", "p1", "health", "running", _iso(hours=7), _iso(hours=7),
         _iso(hours=7), "", ""),
        ("j-fresh-running-probe", "p1", "probe", "running", _iso(hours=7), _iso(minutes=1),
         _iso(minutes=1), "", ""),
    ]
    conn.executemany(
        "INSERT INTO grape_t_sandbox_worker_jobs (id, provider_id, job_type, status, created_at, "
        "started_at, updated_at, finished_at, error) VALUES (?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()

    n = gw._expire_stale_probe_jobs()

    assert n == 3, "old queued cleanup/probe + old running health 应被过期"
    got = dict(conn.execute(
        "SELECT id, status FROM grape_t_sandbox_worker_jobs").fetchall())
    assert got["j-old-cleanup"] == "failed"
    assert got["j-old-probe"] == "failed"
    assert got["j-running-health"] == "failed"
    assert got["j-fresh-cleanup"] == "queued", "新入队 cleanup 不得被误杀"
    assert got["j-fresh-running-probe"] == "running"


def test_cleanup_enqueue_skipped_for_provider_without_worker(monkeypatch):
    monkeypatch.setenv("WORKER_CLEANUP_JOB_ENABLED", "1")
    monkeypatch.setattr(gw, "_provider_has_bound_worker", lambda pid: False)
    calls = []
    monkeypatch.setattr(mgmt_public, "enqueue_sandbox_worker_job",
                        lambda *a, **k: calls.append(a) or "job-x")
    monkeypatch.setattr(mgmt_public, "list_active_sandbox_worker_jobs", lambda *a, **k: [])

    assert gw._cleanup_stale_probe_sandboxes("e5d6cb7e-dead") == 0
    assert calls == [], "无绑定 Worker 的 Provider 不得入队永远无人认领的 cleanup"


def test_cleanup_enqueue_allowed_for_bound_provider(monkeypatch):
    monkeypatch.setenv("WORKER_CLEANUP_JOB_ENABLED", "1")
    monkeypatch.setattr(gw, "_provider_has_bound_worker", lambda pid: True)
    calls = []
    monkeypatch.setattr(mgmt_public, "enqueue_sandbox_worker_job",
                        lambda pid, jt, who: calls.append((pid, jt, who)) or "job-y")
    monkeypatch.setattr(mgmt_public, "list_active_sandbox_worker_jobs", lambda *a, **k: [])

    gw._cleanup_stale_probe_sandboxes("f9166eda-live")
    assert calls == [("f9166eda-live", "cleanup", "system-probe-cleanup")]


def test_cleanup_enqueue_respects_serial_guard(monkeypatch):
    """同 Provider 已有活跃 cleanup 时不再重复入队。"""
    monkeypatch.setenv("WORKER_CLEANUP_JOB_ENABLED", "1")
    monkeypatch.setattr(gw, "_provider_has_bound_worker", lambda pid: True)
    calls = []
    monkeypatch.setattr(mgmt_public, "enqueue_sandbox_worker_job",
                        lambda *a, **k: calls.append(a) or "job-z")
    monkeypatch.setattr(mgmt_public, "list_active_sandbox_worker_jobs",
                        lambda *a, **k: ["active-job"])

    gw._cleanup_stale_probe_sandboxes("f9166eda-live")
    assert calls == []
