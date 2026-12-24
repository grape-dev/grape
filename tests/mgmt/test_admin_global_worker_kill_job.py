"""R2: admin kill endpoint — 归属/执行器预检、worker job 入队、成功后收敛、幂等。

路由：POST /api/admin/global-workers/{provider_id}/sandboxes/{sandbox_id}/kill
实现：src/domains/mgmt/admin/sandbox_providers.py::admin_global_sandbox_kill

覆盖：
1. 未知 Provider / 非全局 Provider（user scope 凭据）→ 404，且不建 worker job；
2. 全局 Provider 但无在线执行器 → 409 NO_KILL_EXECUTOR，且不建 worker job；
3. 有在线 Worker 但平台能力不匹配 → 409 NO_KILL_EXECUTOR，且不建 job；
4. 正常路径：入队 job_type=kill_sandbox、payload_json.sandbox_id 正确；Worker 回报
   succeeded(killed) 后响应透传 status，并在同一次请求内把台账收敛为 killed、
   关联 running 任务收敛为 failed（sandbox_state/task_state/already）；
5. 幂等：第二次 kill 仍 200，already=true，台账/任务不再改写；
6. 箱不在 runtime 台账 → 404 SANDBOX_NOT_FOUND，且不建 job；
7. 收敛抛异常 → kill 仍 200，带 converge_error，不把成功杀箱改成 5xx；
8. Worker 回报 non-killed 时不触发收敛（字段为空、台账不动）。

Worker 由测试内 stub 回报（不依赖真实 Worker/平台），但入队与收敛走真实 DB 路径。
"""
import json
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.api.deps import require_admin
from src.domains.mgmt.admin import global_workers_routes as gw
from src.domains.mgmt.admin.sandbox_providers import admin_global_sandbox_kill
from src.kernel import db_registry

P_OK = "r2-kill-provider"
P_UNKNOWN = "r2-kill-provider-missing"
P_NON_GLOBAL = "r2-kill-provider-user-scope"
P_NO_EXEC = "r2-kill-provider-no-executor"
P_MISMATCH = "r2-kill-provider-mismatch-capability"
CRED_USER = 902201
CRED_OK = 902202
CRED_MISMATCH = 902203
SANDBOX = "sbx-r2-kill-0001"
SANDBOX_MISSING = "sbx-r2-kill-missing"
TASK = "t_r2_kill_running"


def _admin():
    return {"id": 9, "username": "console-admin", "token_type": "admin"}


def _cleanup():
    with db_registry.cursor_for("mgmt", write=True) as c:
        for pid in (P_OK, P_UNKNOWN, P_NON_GLOBAL, P_NO_EXEC, P_MISMATCH):
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
    with db_registry.cursor_for("runtime", write=True) as c:
        for sid in (SANDBOX, SANDBOX_MISSING):
            c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sid,))
        for cid in (CRED_USER, CRED_OK, CRED_MISMATCH):
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TASK,))


def _seed_provider(pid: str, runtime_credential_id: int = 0):
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, updated_by, runtime_credential_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (pid, pid, "cubesandbox", "https://cube.example.test", "", "{}", 1, 10,
             "r2-test", runtime_credential_id))


def _seed_worker(cred_id: int, platform: str):
    """在线 sandbox Worker（global scope + 新鲜心跳），作为 Provider 的主执行器。"""
    now = datetime.now(timezone.utc).isoformat()
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cred_id,))
        c.execute(
            "INSERT INTO runtime_credentials "
            "(id, token_hash, name, device_name, scope, owner_name, cred_type, platform, "
            "status, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (cred_id, f"r2-hash-{cred_id}", f"r2-worker-{cred_id}", f"r2-device-{cred_id}",
             "global", "admin", "sandbox", platform, "active", now))


def _seed_ledger(sandbox_id: str = SANDBOX, state: str = "running",
                 task_id: str = TASK, provider_id: str = P_OK):
    """runtime 台账行（owner=runtime）；测试用 SQLite 具备可选终态列。"""
    now = datetime.now(timezone.utc).isoformat()
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sandbox_id,))
        c.execute(
            "INSERT INTO grape_t_cloud_sandboxes "
            "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, "
            "created_at, last_refresh_at, desired_state, observed_at, generation, "
            "task_id, terminal_reason, tombstone_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"r2-row-{sandbox_id}", "25", "gitcode:r2/test", sandbox_id, "cubesandbox",
             provider_id, state, now, now, state, now, 1, task_id, "", ""))


def _seed_task(task_id: str = TASK, status: str = "running"):
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, status, prompt, "
            "repo_key, issue_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, f"r2-session-{task_id}", 1, status, "r2 admin kill test",
             "gitcode:r2/test", "25", datetime.now(timezone.utc).isoformat()))


def _ledger_row(sandbox_id: str = SANDBOX):
    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT state, terminal_reason, last_refresh_at, task_id "
                  "FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sandbox_id,))
        return c.fetchone()


def _task_row(task_id: str = TASK):
    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT status, exit_code, completed_at, errors, result_text "
                  "FROM agent_tasks WHERE id=?", (task_id,))
        return c.fetchone()


def _job_rows(provider_id: str):
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT id, job_type, payload_json, status, result_json, error "
                  "FROM grape_t_sandbox_worker_jobs WHERE provider_id=? ORDER BY created_at",
                  (provider_id,))
        return c.fetchall()


def _job_count(provider_id: str) -> int:
    return len(_job_rows(provider_id))


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(gw.router, prefix="/api/admin")
    app.dependency_overrides[require_admin] = _admin
    _cleanup()
    try:
        yield TestClient(app)
    finally:
        _cleanup()


def _fake_worker(monkeypatch, outcomes):
    """stub run_sandbox_worker_job：真实入队 + 立即模拟 Worker 回报。"""
    import src.domains.mgmt.public as pub

    real_enqueue = pub.enqueue_sandbox_worker_job
    calls = []

    def fake(provider_id, job_type, created_by="", timeout_sec=120,
             template_ref="", payload=None, *, pending_on_timeout=False,
             reply_wait_sec=None):
        # A4：kill 端点会传 pending_on_timeout/reply_wait_sec；本 stub 直接给回执，走同步成功分支。
        assert pending_on_timeout is True
        job_id = real_enqueue(provider_id, job_type, created_by,
                              template_ref=template_ref, payload=payload)
        outcome = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        calls.append({"job_id": job_id, "provider_id": provider_id,
                      "job_type": job_type, "payload": dict(payload or {}),
                      "created_by": created_by, "timeout_sec": timeout_sec})
        now = datetime.now(timezone.utc).isoformat()
        with db_registry.cursor_for("mgmt", write=True) as c:
            if outcome.get("ok"):
                c.execute("UPDATE grape_t_sandbox_worker_jobs SET status='succeeded', "
                          "result_json=?, updated_at=?, finished_at=? WHERE id=?",
                          (json.dumps(outcome.get("result") or {}), now, now, job_id))
            else:
                c.execute("UPDATE grape_t_sandbox_worker_jobs SET status='failed', "
                          "error=?, updated_at=?, finished_at=? WHERE id=?",
                          (str(outcome.get("error") or "worker job failed"), now, now, job_id))
        return {"ok": bool(outcome.get("ok")), "job_id": job_id,
                "result": outcome.get("result") or {},
                "error": outcome.get("error") or ""}

    monkeypatch.setattr(pub, "run_sandbox_worker_job", fake)
    return calls


def test_kill_unknown_provider_404_and_no_job(client):
    r = client.post(f"/api/admin/global-workers/{P_UNKNOWN}/sandboxes/{SANDBOX}/kill")
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["error_code"] == "PROVIDER_NOT_FOUND"
    assert _job_count(P_UNKNOWN) == 0, "归属校验失败不得创建 worker job"
    with pytest.raises(HTTPException) as ei:
        admin_global_sandbox_kill(P_UNKNOWN, SANDBOX, admin=_admin())
    assert ei.value.status_code == 404


def test_kill_non_global_provider_404_and_no_job(client):
    """Provider 绑定的是 user scope 凭据 = 无全局执行器归属 → 404，不建 job。"""
    _seed_worker(CRED_USER, "cubesandbox")
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("UPDATE runtime_credentials SET scope='user', owner_name='alice' WHERE id=?",
                  (CRED_USER,))
    _seed_provider(P_NON_GLOBAL, runtime_credential_id=CRED_USER)

    r = client.post(f"/api/admin/global-workers/{P_NON_GLOBAL}/sandboxes/{SANDBOX}/kill")
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["error_code"] == "PROVIDER_NOT_FOUND"
    assert _job_count(P_NON_GLOBAL) == 0, "非全局 Provider 不得创建 worker job"


def test_kill_without_online_executor_409_and_no_job(client):
    """全局 Provider 但没有任何绑定的在线 Worker → 入队前 409，不留 job（分支不变）。"""
    _seed_provider(P_NO_EXEC)

    r = client.post(f"/api/admin/global-workers/{P_NO_EXEC}/sandboxes/{SANDBOX}/kill")
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "NO_KILL_EXECUTOR"
    assert detail["executor_state"] == "none"
    assert _job_count(P_NO_EXEC) == 0, "无执行器不得创建 worker job"


def test_kill_executor_capability_mismatch_409_and_no_job(client):
    """在线 Worker 只支持 devbox，而 Provider 是 cubesandbox → 409，不留 job。"""
    _seed_worker(CRED_MISMATCH, "devbox")
    _seed_provider(P_MISMATCH, runtime_credential_id=CRED_MISMATCH)

    r = client.post(f"/api/admin/global-workers/{P_MISMATCH}/sandboxes/{SANDBOX}/kill")
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "NO_KILL_EXECUTOR"
    assert detail["executor_state"] == "capability_mismatch"
    assert _job_count(P_MISMATCH) == 0, "能力不匹配不得创建 worker job"


def test_kill_enqueues_job_then_converges_ledger_and_task(client, monkeypatch):
    _seed_worker(CRED_OK, "cubesandbox")
    _seed_provider(P_OK, runtime_credential_id=CRED_OK)
    _seed_ledger()
    _seed_task()
    calls = _fake_worker(monkeypatch, [{"ok": True, "result": {"status": "killed"}}])

    r = client.post(f"/api/admin/global-workers/{P_OK}/sandboxes/{SANDBOX}/kill")
    assert r.status_code == 200, r.text
    assert r.json() == {"sandbox_id": SANDBOX, "status": "killed",
                        "worker_job_id": calls[0]["job_id"],
                        "sandbox_state": "killed", "task_state": "failed",
                        "already": False}

    assert len(calls) == 1
    assert calls[0]["provider_id"] == P_OK
    assert calls[0]["job_type"] == "kill_sandbox"
    assert calls[0]["payload"]["sandbox_id"] == SANDBOX
    assert calls[0]["created_by"] == "console-admin"
    assert calls[0]["timeout_sec"] >= 5

    rows = _job_rows(P_OK)
    assert len(rows) == 1
    assert rows[0][1] == "kill_sandbox", "job_type 必须落库为 kill_sandbox"
    payload = json.loads(rows[0][2])
    assert payload["sandbox_id"] == SANDBOX
    assert payload.get("_trace_id"), "A13: 入队必须带 trace_id"
    assert rows[0][3] == "succeeded"
    assert json.loads(rows[0][4])["status"] == "killed"

    ledger = _ledger_row()
    assert ledger[0] == "killed", "kill 成功后台账必须立即 killed（不等 sweeper）"
    assert ledger[1] == "admin_killed"
    assert ledger[2], "killed 时间戳必须写入"
    task = _task_row()
    assert task[0] == "failed", "关联 running 任务必须同请求内收敛"
    assert task[1] == -1
    assert task[2], "completed_at 必须写入"
    assert "admin killed" in (task[3] or "")
    assert "console-admin" in (task[3] or "")
    assert "admin killed" in (task[4] or "")


def test_kill_is_idempotent_and_second_call_reports_already(client, monkeypatch):
    """第一次收敛；第二次 Worker 仍回报 killed，台账/任务不再改写 → already=true。"""
    _seed_worker(CRED_OK, "cubesandbox")
    _seed_provider(P_OK, runtime_credential_id=CRED_OK)
    _seed_ledger()
    _seed_task()
    calls = _fake_worker(monkeypatch, [
        {"ok": True, "result": {"status": "killed"}},
        {"ok": True, "result": {"status": "killed"}},
    ])

    first = client.post(f"/api/admin/global-workers/{P_OK}/sandboxes/{SANDBOX}/kill")
    second = client.post(f"/api/admin/global-workers/{P_OK}/sandboxes/{SANDBOX}/kill")
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["status"] == "killed"
    assert first.json()["already"] is False
    assert second.json()["status"] == "killed"
    assert second.json()["already"] is True
    assert second.json()["sandbox_state"] == "killed"
    assert second.json()["task_state"] == "failed"
    assert len(calls) == 2
    assert calls[0]["job_id"] != calls[1]["job_id"], "每次 kill 是一条独立台账"

    rows = _job_rows(P_OK)
    assert len(rows) == 2
    assert {r[1] for r in rows} == {"kill_sandbox"}
    assert [json.loads(r[2])["sandbox_id"] for r in rows] == [SANDBOX, SANDBOX]
    assert {r[3] for r in rows} == {"succeeded"}


def test_kill_unknown_sandbox_404_and_no_job(client):
    """箱不在 runtime 台账 → 404 SANDBOX_NOT_FOUND，不建 job（与 runtime DELETE kill 同语义）。"""
    _seed_worker(CRED_OK, "cubesandbox")
    _seed_provider(P_OK, runtime_credential_id=CRED_OK)

    r = client.post(f"/api/admin/global-workers/{P_OK}/sandboxes/{SANDBOX_MISSING}/kill")
    assert r.status_code == 404, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "SANDBOX_NOT_FOUND"
    assert _job_count(P_OK) == 0, "箱不存在不得创建 worker job"


def test_kill_sandbox_owned_by_other_provider_404_and_no_job(client):
    """URL provider 与台账归属不一致 → 404，不建 job（防止跨 provider 写终态）。"""
    _seed_worker(CRED_OK, "cubesandbox")
    _seed_provider(P_OK, runtime_credential_id=CRED_OK)
    _seed_ledger(provider_id="r2-kill-provider-other")

    r = client.post(f"/api/admin/global-workers/{P_OK}/sandboxes/{SANDBOX}/kill")
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["error_code"] == "SANDBOX_NOT_FOUND"
    assert _job_count(P_OK) == 0, "归属不一致不得创建 worker job"
    assert _ledger_row()[0] == "running", "预检 404 不得改写台账"


def test_kill_returns_200_with_converge_error_when_converge_raises(client, monkeypatch):
    """平台已杀（worker 回报 killed），收敛异常只降级为 converge_error，不得 5xx。"""
    _seed_worker(CRED_OK, "cubesandbox")
    _seed_provider(P_OK, runtime_credential_id=CRED_OK)
    _seed_ledger()
    _seed_task()
    calls = _fake_worker(monkeypatch, [{"ok": True, "result": {"status": "killed"}}])

    import src.domains.runtime.public as runtime_public

    def _boom(*args, **kwargs):
        raise RuntimeError("runtime ledger unavailable")

    monkeypatch.setattr(runtime_public, "converge_admin_sandbox_kill", _boom)

    r = client.post(f"/api/admin/global-workers/{P_OK}/sandboxes/{SANDBOX}/kill")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "killed"
    assert body["worker_job_id"] == calls[0]["job_id"]
    assert body["converge_error"] == "runtime ledger unavailable"
    assert body["sandbox_state"] == ""
    assert body["already"] is False
    # kill job 本身成功落库；收敛失败不回滚 job。
    assert _job_rows(P_OK)[0][3] == "succeeded"


def test_kill_non_killed_worker_result_skips_convergence(client, monkeypatch):
    """Worker 回报 kill_failed → 不触发收敛，台账保持 running。"""
    _seed_worker(CRED_OK, "cubesandbox")
    _seed_provider(P_OK, runtime_credential_id=CRED_OK)
    _seed_ledger()
    _seed_task()
    _fake_worker(monkeypatch, [{"ok": True, "result": {"status": "kill_failed"}}])

    r = client.post(f"/api/admin/global-workers/{P_OK}/sandboxes/{SANDBOX}/kill")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "kill_failed"
    assert body["sandbox_state"] == ""
    assert body["task_state"] == ""
    assert body["already"] is False
    assert _ledger_row()[0] == "running"
    assert _task_row()[0] == "running"