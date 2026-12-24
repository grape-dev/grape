"""P0 Probe 执行器预检：无执行器/能力不匹配 409 且不落 job；忙 → queued（不是 409）。

覆盖验收：
- count=0（无绑定 / 未 active / 心跳超 TTL）→ 409 ``NO_PROBE_EXECUTOR``，不产生 job 行；
- 有在线 Worker 但平台能力不匹配 → 409 ``NO_MATCHING_CAPABILITY``；
- 有可用 Worker → queued，响应带 executor_count/executor_state；
- 该 Provider 已有未过期租约的 running 作业（Worker 忙）→ 仍 queued，executor_state=busy；
- GET /admin/global-workers 的 Provider 行带派生执行器字段（不建影子表）。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest


def _admin():
    return {"id": 9, "username": "console-admin", "token_type": "admin"}


def _iso(offset_seconds: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).isoformat()


def _cleanup(pid: str = "") -> None:
    from src.kernel.session_manager import db, db_lock

    if not pid:
        return
    with db_lock:
        c = db.cursor()
        c.execute("SELECT credential_id FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
        cids = [r[0] for r in (c.fetchall() or [])]
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
        for cid in cids:
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        db.commit()


@pytest.fixture()
def provider(monkeypatch):
    """真建一个 global Provider + sandbox credential + primary 绑定（走真实入口）。"""
    from src.domains.mgmt.admin.global_workers_routes import (GlobalWorkerBody,
                                                              admin_create_global_worker)
    from src.kernel import crypto, worker_package

    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    out = admin_create_global_worker(
        GlobalWorkerBody(name="gw-exec-" + uuid.uuid4().hex[:8], platform="cubesandbox",
                         provider_mode="new", endpoint="https://cube.example.test",
                         api_key="test-key", max_sandboxes=5, template_governance="review"),
        request=None, admin=_admin())
    pid = str(out["provider_id"])
    cid = int(out["id"])
    try:
        yield pid, cid
    finally:
        _cleanup(pid)


def _set_worker(cid: int, *, platform: str, last_seen: str | None, status: str = "active") -> None:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE runtime_credentials SET cred_type='sandbox', platform=?, status=?, "
                  "last_seen_at=? WHERE id=?", (platform, status, last_seen, cid))
        db.commit()


def _set_provider_platform(pid: str, platform: str) -> None:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_provider_config SET platform=? WHERE id=?", (platform, pid))
        db.commit()


def _insert_template(pid: str) -> str:
    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock

    tpl_id = new_row_uid()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO grape_t_sandbox_templates "
                  "(id, name, provider_id, template_id, enabled, source, review_status, "
                  "visibility, probe_status, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (tpl_id, "probe", pid, "tpl-probe", 0, "admin", "draft", "global",
                   "pending", "now", "now"))
        db.commit()
    return tpl_id


def _job_rows(pid: str) -> list[tuple]:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, status, claimed_by FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? ORDER BY created_at", (pid,))
        return list(c.fetchall() or [])


def test_no_executor_409_and_no_job_created(provider):
    """无在线执行器（未心跳 / 心跳超 TTL）→ 409 NO_PROBE_EXECUTOR，且不落 job。"""
    from fastapi import HTTPException

    from src.domains.mgmt.admin.executor_precheck import probe_executor_gate
    from src.domains.mgmt.admin.global_workers_routes import admin_create_probe_job

    pid, cid = provider
    # 1) 新建 Worker 尚未心跳（last_seen NULL）→ 不算在线执行器
    _set_worker(cid, platform="cubesandbox", last_seen=None)
    with pytest.raises(HTTPException) as ei:
        probe_executor_gate(pid)
    assert ei.value.status_code == 409
    assert ei.value.detail["code"] == "NO_PROBE_EXECUTOR"
    assert ei.value.detail["error_code"] == "NO_PROBE_EXECUTOR"
    # P1-7：与 scan/check 同一错误组口径（§10.22.6），前端只需按 group 归类
    assert ei.value.detail["error_group"] == "WORKER_OFFLINE"
    assert ei.value.detail["executor_count"] == 0

    # 2) 心跳超 TTL（默认 120s）同样判定为无执行器
    _set_worker(cid, platform="cubesandbox", last_seen=_iso(-600))
    with pytest.raises(HTTPException) as ei2:
        probe_executor_gate(pid)
    assert ei2.value.detail["code"] == "NO_PROBE_EXECUTOR"
    assert ei2.value.detail["error_group"] == "WORKER_OFFLINE"

    # 3) 入队入口同样 409（且在模板校验/缓存分支之前），不产生任何 job 行
    before = _job_rows(pid)
    with pytest.raises(HTTPException) as ei3:
        admin_create_probe_job(pid, "does-not-matter", body=None, admin=_admin())
    assert ei3.value.status_code == 409
    assert ei3.value.detail["error_code"] == "NO_PROBE_EXECUTOR"
    assert ei3.value.detail["error_group"] == "WORKER_OFFLINE"
    assert _job_rows(pid) == before == []


def test_capability_mismatch_409(provider):
    """有在线 Worker，但登记平台不覆盖 Provider 平台 → 409 NO_MATCHING_CAPABILITY。"""
    from fastapi import HTTPException

    from src.domains.mgmt.admin.executor_precheck import probe_executor_gate

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=_iso())
    _set_provider_platform(pid, "devbox")
    with pytest.raises(HTTPException) as ei:
        probe_executor_gate(pid)
    assert ei.value.status_code == 409
    assert ei.value.detail["code"] == "NO_MATCHING_CAPABILITY"
    assert ei.value.detail["executor_count"] == 1  # 在线 1 台，但能力不覆盖
    # 能力不匹配不是「离线」：不得带 WORKER_OFFLINE 错误组（P1-7 明确不加）
    assert "error_group" not in ei.value.detail


def test_available_enqueues_and_busy_still_queues(provider):
    """可用 → queued(available)；同 Provider 有未过期 running 作业 → 仍 queued(busy)。"""
    from src.domains.mgmt.admin.executor_precheck import provider_executor_snapshots
    from src.domains.mgmt.admin.global_workers_routes import admin_create_probe_job
    from src.kernel.session_manager import db, db_lock

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=_iso())
    tpl_id = _insert_template(pid)

    snap = provider_executor_snapshots([pid])[pid]
    assert snap["executor_count"] == 1
    assert snap["executor_state"] == "available"

    r1 = admin_create_probe_job(pid, tpl_id, body=None, admin=_admin())
    assert r1["status"] == "queued"
    assert r1["executor_state"] == "available"
    assert r1["executor_count"] == 1
    assert len(_job_rows(pid)) == 1

    # 模拟 Worker 认领：running + 未过期租约 → 执行器忙，但仍可排队（不得 409）
    with db_lock:
        c = db.cursor()
        # started_at 必须一起写：_recover_stale_probe_jobs 会按 started_at 判「僵尸 running」
        # （空串 < 超时阈值 → 当场标 failed），那样第二次入队会新建 job 而不是复用。
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET status='running', claimed_by=?, "
                  "lease_until=?, started_at=? WHERE id=?",
                  ("worker:ecs-test", _iso(300), _iso(), r1["job_id"]))
        db.commit()
    assert provider_executor_snapshots([pid])[pid]["executor_state"] == "busy"

    r2 = admin_create_probe_job(pid, tpl_id, body=None, admin=_admin())
    assert r2["reused"] is True            # 复用进行中的作业，不是 409
    assert r2["executor_state"] == "busy"
    assert len(_job_rows(pid)) == 1        # 没有新增 job 行


def test_provider_list_exposes_executor_fields(provider):
    """Provider 列表派生字段：executor_count/state/last_seen + connection_*（source=worker）。"""
    from src.domains.mgmt.admin.global_workers_routes import admin_list_sandbox_inventory

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=_iso())
    data = admin_list_sandbox_inventory(admin=_admin())
    row = next((p for p in (data.get("providers") or [])
                if str(p.get("provider_id")) == pid), None)
    assert row is not None, "newly created global provider must be listed"
    assert row["executor_count"] == 1
    assert row["executor_state"] == "available"
    assert row["executor_last_seen"], "last_seen must be surfaced for the executor"
    assert row["connection_source"] == "worker"
    assert row["connection_status"] in ("unknown", "connected", "failed", "stale")
def test_cached_probe_returns_result_without_creating_a_job(provider):
    """cache-first 不得伪造 job：ok+ready+engines 且 force=false → 直接回结果，不落 job 行。

    根因回归：旧实现为“缓存命中”INSERT 一条 succeeded 假 job（claimed_by/template_ref/
    started_at 全空），UI 轮询只能看到一条没人执行的“已完成”，点 Probe 表现为无响应。
    """
    from src.domains.mgmt.admin.global_workers_routes import ProbeJobBody, admin_create_probe_job

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=_iso())
    tpl_id = _insert_template(pid)
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_templates SET probe_status='ok', source_status='ready', "
                  "engines=? WHERE id=?", (json.dumps([{"engine": "hermes"}]), tpl_id))
        db.commit()

    before = _job_rows(pid)
    r = admin_create_probe_job(pid, tpl_id, body=None, admin=_admin())
    assert r["cached"] is True and r["reused"] is True
    assert r["job_id"] == "", "缓存命中不得返回伪造的 job_id"
    assert r["status"] == "succeeded"
    assert r["engines"] == ["hermes"]
    assert r["executor_state"] == "available"
    assert _job_rows(pid) == before == [], "缓存命中不得新增任何 probe job 行"

    # force=true 绕过缓存 → 仍回到 Worker 队列（真 job 行，queued）
    r2 = admin_create_probe_job(pid, tpl_id, body=ProbeJobBody(force=True), admin=_admin())
    assert not r2.get("cached")
    assert r2["job_id"]
    assert r2["status"] == "queued"
    assert len(_job_rows(pid)) == 1


def test_templates_payload_marks_legacy_synthetic_probe_jobs(provider):
    """G3：模板列表带 claimed_by/attempt/started_at，并标记无 Worker 的历史合成 job。"""
    from src.domains.mgmt.admin.global_workers_routes import admin_list_templates

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=_iso())
    tpl_id = _insert_template(pid)
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_templates SET probe_status='ok', source_status='ready', "
                  "engines=? WHERE id=?", (json.dumps([{"engine": "hermes"}]), tpl_id))
        # 旧缓存分支留下的合成 job：succeeded 但没人认领、attempt=0
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, template_ref, status, result_json, created_by, "
                  "created_at, started_at, finished_at, updated_at, claimed_by, attempt) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("legacy-job", pid, tpl_id, "tpl-probe", "succeeded",
                   json.dumps({"engines": ["hermes"], "probe_status": "ok"}), "admin",
                   _iso(-60), _iso(-60), _iso(-60), _iso(-60), "", 0))
        db.commit()

    data = admin_list_templates(pid, admin=_admin())
    t = next(x for x in (data.get("templates") or []) if x["id"] == tpl_id)
    assert t["probe_claimed_by"] == ""
    assert t["probe_attempt"] == 0
    assert t["probe_started_at"]
    assert t["probe_legacy_synthetic"] is True
    assert t["probe_status"] == "ok", "历史标记不得改写模板 probe_status"

    # 新的一次真实执行（有 claimed_by / attempt=1）覆盖标记
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, template_ref, status, result_json, created_by, "
                  "created_at, started_at, finished_at, updated_at, claimed_by, attempt) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("real-job", pid, tpl_id, "tpl-probe", "succeeded",
                   json.dumps({"engines": ["hermes"], "probe_status": "ok"}), "admin",
                   _iso(1), _iso(1), _iso(2), _iso(2), "worker:ecs-test", 1))
        db.commit()
    data2 = admin_list_templates(pid, admin=_admin())
    t2 = next(x for x in (data2.get("templates") or []) if x["id"] == tpl_id)
    assert t2["probe_claimed_by"] == "worker:ecs-test"
    assert t2["probe_attempt"] == 1
    assert t2["probe_legacy_synthetic"] is False


class _FakeResponse:
    """模拟 FastAPI Response：默认 202（路由 status_code），缓存命中必须被改成 200。"""

    def __init__(self):
        self.status_code = 202


def test_cached_probe_returns_http_200_and_force_keeps_202(provider):
    """G5：cache-hit → 200；force=true 走真实入队仍 202（body 语义不变）。"""
    from src.domains.mgmt.admin.global_workers_routes import ProbeJobBody, admin_create_probe_job

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=_iso())
    tpl_id = _insert_template(pid)
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_templates SET probe_status='ok', source_status='ready', "
                  "engines=? WHERE id=?", (json.dumps([{"engine": "hermes"}]), tpl_id))
        db.commit()

    resp_cached = _FakeResponse()
    r = admin_create_probe_job(pid, tpl_id, body=None, admin=_admin(), response=resp_cached)
    assert resp_cached.status_code == 200, "缓存命中必须是 200，不是 202"
    assert r["cached"] is True and r["job_id"] == "" and r["engines"] == ["hermes"]

    resp_force = _FakeResponse()
    r2 = admin_create_probe_job(pid, tpl_id, body=ProbeJobBody(force=True), admin=_admin(),
                                response=resp_force)
    assert resp_force.status_code == 202, "force=true 仍是“已接受新任务”，保持 202"
    assert r2["job_id"] and r2["status"] == "queued"

def test_scan_job_soft_queues_when_no_executor_or_capability_mismatch(provider):
    """兼容改造：管理台 scan-jobs 无在线执行器/能力不匹配均软入队，不直接 409。"""
    from src.domains.mgmt.admin.global_workers_routes import admin_create_scan_job

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=None)
    r1 = admin_create_scan_job(pid, admin=_admin())
    assert r1["status"] == "queued" and r1["job_id"]
    assert r1["reason"] == "NO_SCAN_EXECUTOR"

    # 心跳超 TTL 同样软入队并复用已有 queued 行（不产生第二条）
    _set_worker(cid, platform="cubesandbox", last_seen=_iso(-600))
    r2 = admin_create_scan_job(pid, admin=_admin())
    assert r2["reused"] is True and r2["job_id"] == r1["job_id"]
    assert r2["reason"] == "NO_SCAN_EXECUTOR"

    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='scan'", (pid,))
        assert int(c.fetchone()[0] or 0) == 1, "软入队应落 1 条 queued scan job"

    # 能力不匹配仍入队（管理台内部端点），reason 为独立错误码
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='scan'", (pid,))
        db.commit()
    _set_worker(cid, platform="cubesandbox", last_seen=_iso())
    _set_provider_platform(pid, "devbox")
    r3 = admin_create_scan_job(pid, admin=_admin())
    assert r3["status"] == "queued" and r3["job_id"]
    assert r3["reason"] == "NO_MATCHING_CAPABILITY"
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='scan'", (pid,))
        assert int(c.fetchone()[0] or 0) == 1


def test_scan_templates_soft_queues_when_no_executor(provider):
    """兼容改造：管理台 scan-templates 无在线执行器时返回 200 形状 queued，不 409。"""
    from src.domains.mgmt.admin.global_workers_routes import admin_scan_templates

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=None)
    res = admin_scan_templates(pid, admin=_admin())
    assert res["status"] == "queued" and res["worker_job_id"]
    assert res["job_id"] == res["worker_job_id"]
    assert res["reason"] == "NO_SCAN_EXECUTOR"
    assert res["scanned"] == 0 and res["valid"] == 0
    res2 = admin_scan_templates(pid, admin=_admin())
    assert res2["reused"] is True and res2["job_id"] == res["job_id"]
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='scan'", (pid,))
        assert int(c.fetchone()[0] or 0) == 1


def test_observe_requires_online_executor(provider):
    """沙箱页“刷新观测”服务端同闸：无在线执行器 → 409。"""
    from fastapi import HTTPException

    from src.domains.mgmt.admin.global_workers_routes import admin_global_provider_observe

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=None)
    with pytest.raises(HTTPException) as ei:
        admin_global_provider_observe(pid, admin=_admin())
    assert ei.value.status_code == 409
    assert ei.value.detail["error_code"] == "NO_PROBE_EXECUTOR"
    assert ei.value.detail["error_group"] == "WORKER_OFFLINE"


def test_observe_enqueue_writes_audit_log(monkeypatch, provider):
    """observe 入队必须留审计：记录操作人、目标 provider 和 job_id。"""
    from src.domains.mgmt import public as mgmt_public
    from src.domains.mgmt.admin.global_workers_routes import admin_global_provider_observe
    from src.domains.mgmt.auth import audit as audit_module

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=_iso())
    captured: dict = {}

    def fake_enqueue(provider_id, job_type, **kwargs):
        captured["enqueue"] = (provider_id, job_type, kwargs)
        return "job-observe-1"

    def fake_audit(event, **kwargs):
        captured["audit"] = (event, kwargs)

    monkeypatch.setattr(mgmt_public, "enqueue_sandbox_worker_job", fake_enqueue)
    monkeypatch.setattr(audit_module, "log_audit", fake_audit)
    out = admin_global_provider_observe(pid, admin=_admin())
    assert out["job_id"] == "job-observe-1"
    assert captured["enqueue"][:2] == (pid, "observe")
    event, audit = captured["audit"]
    assert event == "admin_provider_observe_enqueued"
    assert audit["operator_id"] == 9
    assert audit["detail"]["provider_id"] == pid
    assert audit["detail"]["action"] == "observe_enqueue"
    assert audit["detail"]["job_id"] == "job-observe-1"


# ── Worker / LLM / effective 四层状态（2026-12-22）───────────────────────────
_SYSTEM_LLM_DDL = (
    "CREATE TABLE IF NOT EXISTS grape_t_system_llm_credentials ("
    "id TEXT PRIMARY KEY, engine_type VARCHAR(64) NOT NULL DEFAULT 'common', "
    "provider VARCHAR(64) NOT NULL, api_key_enc TEXT NOT NULL, "
    "base_url VARCHAR(512) DEFAULT '', model VARCHAR(128) DEFAULT '', "
    "enabled INTEGER DEFAULT 1, created_by VARCHAR(64) DEFAULT '', "
    "updated_by VARCHAR(64) DEFAULT '', created_at TEXT, updated_at TEXT, "
    "UNIQUE(engine_type))")


def _ensured_system_llm_table() -> None:
    """基线测试库未建 system LLM 表（生产由 mgmt 迁移建）：按同一 DDL 补齐。"""
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        db.cursor().execute(_SYSTEM_LLM_DDL)
        db.commit()


def _clear_system_llm() -> None:
    from src.kernel.session_manager import db, db_lock

    _ensured_system_llm_table()
    with db_lock:
        db.cursor().execute("DELETE FROM grape_t_system_llm_credentials")
        db.commit()


def _insert_system_llm(engine_type: str = "common") -> None:
    import uuid

    from src.kernel.session_manager import db, db_lock

    _ensured_system_llm_table()
    with db_lock:
        db.cursor().execute(
            "INSERT INTO grape_t_system_llm_credentials "
            "(id, engine_type, provider, api_key_enc, base_url, model, enabled) "
            "VALUES (?,?,?,?,?,?,1)",
            ("sys-" + uuid.uuid4().hex[:12], engine_type, "custom", "enc:key", "", "m"))
        db.commit()


def test_status_no_system_llm_blocks_llm_but_not_worker(provider):
    """系统 LLM 未配置：effective=blocked_no_llm，但 worker_available 仍为真。

    现场问题：只报一个 available 布尔时，UI/运维会把「没配 LLM」误读成「Worker 挂了」。
    """
    from src.domains.mgmt.admin.executor_precheck import provider_status_fields

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=_iso())
    _clear_system_llm()
    st = provider_status_fields([pid])[pid]
    assert st["worker_state"] == "online"
    assert st["executor_state"] == "available"
    assert st["llm_state"] == "missing_system"
    assert st["llm_configured"] is False
    assert st["effective_state"] == "blocked_no_llm"
    assert st["worker_available"] is True, "缺系统 LLM 不得把 Worker 整体判不可用"
    assert st["reason"] == "LLM_NOT_CONFIGURED"


def test_status_available_once_system_llm_configured(provider):
    from src.domains.mgmt.admin.executor_precheck import provider_status_fields

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=_iso())
    _clear_system_llm()
    _insert_system_llm("common")
    try:
        st = provider_status_fields([pid])[pid]
        assert st["llm_state"] == "configured"
        assert st["llm_configured"] is True
        assert st["effective_state"] == "available"
        assert st["reason"] == ""
    finally:
        _clear_system_llm()


def test_status_no_worker_is_blocked_no_worker(provider):
    """无执行器（未心跳）→ effective=blocked_no_worker；LLM 已配置也不改变结论。"""
    from src.domains.mgmt.admin.executor_precheck import provider_status_fields

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=None)
    _insert_system_llm("common")
    try:
        st = provider_status_fields([pid])[pid]
        assert st["worker_state"] == "offline"
        assert st["executor_state"] == "none"
        assert st["effective_state"] == "blocked_no_worker"
        assert st["worker_available"] is False
        assert st["reason"] == "NO_EXECUTOR"
    finally:
        _clear_system_llm()


def test_provider_and_worker_rows_expose_status_fields(provider):
    """GET /admin/global-workers：Provider 行与 Worker 行都带状态字段（不是裸 available）。"""
    from src.domains.mgmt.admin.global_workers_routes import admin_list_sandbox_inventory

    pid, cid = provider
    _set_worker(cid, platform="cubesandbox", last_seen=_iso())
    _clear_system_llm()
    data = admin_list_sandbox_inventory(admin=_admin())
    row = next(p for p in (data.get("providers") or []) if str(p.get("provider_id")) == pid)
    assert row["llm_state"] == "missing_system"
    assert row["llm_configured"] is False
    assert row["effective_state"] == "blocked_no_llm"
    assert row["worker_state"] == "online"
    assert row["worker_available"] is True
    wr = next(w for w in (data.get("workers") or [])
              if int(w.get("credential_id") or 0) == cid)
    # Worker 行按 Worker 维度：在线 Worker 的 effective 不再被 Provider 的
    # blocked_no_llm 覆盖（LLM 属 Provider/执行面维度，Provider 行仍为 blocked_no_llm）。
    assert wr["worker_state"] == "online"
    assert wr["worker_available"] is True
    assert wr["executor_state"] == "available"
    assert wr["effective_state"] == "available"
    assert wr["reason"] == ""
    assert wr["llm_state"] == "missing_system"  # LLM 事实仍透出，只是不决定 Worker 行


def test_offline_worker_row_is_blocked_no_worker_not_provider_llm(provider, monkeypatch):
    """Worker 行状态矩阵（评审第 4 组现场复现）。

    Provider 有 1 台在线 Worker 且系统 LLM 缺失 → Provider 行 blocked_no_llm；
    另一台心跳过期的 Worker 行必须 blocked_no_worker/NO_EXECUTOR，不得继承
    Provider 的 blocked_no_llm，也不得把 Provider 的 available 抄到自己头上。
    """
    from src.domains.mgmt.admin.global_workers_routes import admin_list_sandbox_inventory
    from src.domains.mgmt.admin.global_workers_workers import (
        GlobalWorkerBody,
        admin_create_global_worker,
    )
    from src.kernel import worker_package

    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    pid, cid_online = provider
    _set_worker(cid_online, platform="cubesandbox", last_seen=_iso())
    # 第二台 Worker：attach 到同一 Provider，心跳已过期。
    out2 = admin_create_global_worker(
        GlobalWorkerBody(name="gw-mx-" + uuid.uuid4().hex[:8], platform="cubesandbox",
                         provider_mode="attach", provider_id=pid, max_sandboxes=5,
                         template_governance="review"),
        request=None, admin=_admin())
    cid_stale = int(out2["id"])
    _set_worker(cid_stale, platform="cubesandbox", last_seen=_iso(-3600))
    _clear_system_llm()
    try:
        data = admin_list_sandbox_inventory(admin=_admin())
        prow = next(p for p in (data.get("providers") or [])
                    if str(p.get("provider_id")) == pid)
        # Provider 聚合行保持现状：LLM 缺失 + 有在线执行器 → blocked_no_llm。
        assert prow["worker_state"] == "online"
        assert prow["worker_available"] is True
        assert prow["effective_state"] == "blocked_no_llm"
        assert prow["reason"] == "LLM_NOT_CONFIGURED"

        by_cid = {int(w.get("credential_id") or 0): w for w in (data.get("workers") or [])}
        assert by_cid[cid_online]["worker_state"] == "online"
        assert by_cid[cid_online]["worker_available"] is True
        assert by_cid[cid_online]["effective_state"] == "available"
        assert by_cid[cid_stale]["worker_state"] == "offline"
        assert by_cid[cid_stale]["worker_available"] is False
        assert by_cid[cid_stale]["executor_state"] == "none"
        assert by_cid[cid_stale]["effective_state"] == "blocked_no_worker"
        assert by_cid[cid_stale]["reason"] == "NO_EXECUTOR"
    finally:
        _clear_system_llm()