"""任务自报完成端点测试（issue-45-task-complete-endpoint-design.md）。

覆盖：会话 token 自动定位（T1）、作用域不匹配（T2/T3）、JWT 用户维度（T4 正/T5 反）、
终态幂等（T6）、未认证（T7）。
"""

import os

import sys

import uuid

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_task_complete.db")

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest

from fastapi.testclient import TestClient

from src.api import auth_token

from src.api.main import app

from src.kernel.auth_sdk.jwt_utils import create_access_token

from src.kernel.session_manager import db, db_lock

from src.domains.mgmt.user import db as user_db

from src.domains.mgmt.auth import grape_account_db

from src.api.db_setup import init_database

init_database()

REPO = "gitcode:o/r"

TASK = "t_complete_test"

_client = TestClient(app)

@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM session_api_tokens WHERE id LIKE 'test_%' OR id LIKE 'sess_%' OR session_key LIKE 'test_%'")
        c.execute("DELETE FROM api_tokens WHERE user_id IN (SELECT id FROM grape_accounts WHERE username LIKE 'test_%' OR username LIKE 'tc_%')")
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TASK,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM session_api_tokens WHERE id LIKE 'test_%' OR id LIKE 'sess_%' OR session_key LIKE 'test_%'")
        c.execute("DELETE FROM api_tokens WHERE user_id IN (SELECT id FROM grape_accounts WHERE username LIKE 'test_%' OR username LIKE 'tc_%')")
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TASK,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO,))
        db.commit()

def _seed_task(status="running"):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, prompt, status) "
            "VALUES (?, 'sess', 1, ?, 'vod', 'p', ?)",
            (TASK, REPO, status),
        )
        db.commit()

def _session_token(repo=REPO, session_key=TASK) -> str:
    return auth_token.issue_session_token(session_key=session_key, repo_key=repo, agent_type="vod")

def _task_status() -> str:
    with db_lock:
        r = db.cursor().execute("SELECT status FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
        return r[0] if r else None

def _post_complete(token, payload, headers=None):
    h = {"Authorization": f"Bearer {token}"}
    if headers:
        h.update(headers)
    return _client.post("/api/tasks/complete", json=payload, headers=h)

def test_t1_session_token_auto_locates_and_completes():
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "已完成审视。"})
    assert r.status_code == 200
    assert r.json()["status"] == "completed"
    assert _task_status() == "completed"

def test_t2_foreign_session_cannot_target_other_task():
    _seed_task("running")
    tok = _session_token(session_key="t_another")  # 该 token 只能定位它自己的 session
    # 会话 token 派生的 task_id=自己的 session_key（t_another），查无此任务 → 404（天然防他写）
    assert _post_complete(tok, {"result_text": "x"}).status_code == 404
    assert _task_status() == "running"

def test_t3_repo_mismatch_forbidden():
    _seed_task("running")
    tok = _session_token(repo="gitcode:other/r")
    assert _post_complete(tok, {"result_text": "x"}).status_code == 403

def test_t4_jwt_user_with_managed_repo_allowed():
    _seed_task("running")
    u = grape_account_db.create_grape_account(f"tc_{uuid.uuid4().hex[:6]}", email=None, password="pw")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                  (REPO, "o", "r", "o/r"))
        c.execute("INSERT INTO user_repos (repo_key, user_id, is_join, is_admin) VALUES (?,?,1,1)",
                  (REPO, u["id"]))
        db.commit()
    jwt = create_access_token(u["id"], u["username"])
    r = _post_complete(jwt, {"task_id": TASK, "result_text": "用户维度完成"})
    assert r.status_code == 200
    assert _task_status() == "completed"

def test_t5_jwt_user_without_repo_forbidden():
    _seed_task("running")
    u = grape_account_db.create_grape_account(f"tc2_{uuid.uuid4().hex[:6]}", email=None, password="pw")
    jwt = create_access_token(u["id"], u["username"])
    assert _post_complete(jwt, {"task_id": TASK, "result_text": "x"}).status_code == 403
    assert _task_status() == "running"

def test_t6_terminal_idempotent():
    _seed_task("completed")
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "x"})
    assert r.status_code == 200
    assert r.json()["already"] is True
    assert r.json()["status"] == "completed"

def test_t7_no_token_401():
    assert _client.post("/api/tasks/complete", json={"result_text": "x"}).status_code == 401

def test_t8_structured_fields_compose_result_text():
    import json
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {
        "actions": ["改代码", "push"],
        "conclusion": "已修复待重审",
        "artifacts": ["PR #1", "commit abc"],
        "next_step": "qa_review",
        "issue_summary": "已修复 | 待重审",
    })
    assert r.status_code == 200
    with db_lock:
        row = db.cursor().execute("SELECT result_text FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    d = json.loads(row[0])
    assert d["conclusion"] == "已修复待重审"
    assert d["actions"] == ["改代码", "push"]
    assert "PR #1" in d["artifacts"]
    assert d["next_step"] == "qa_review"

def test_t9_narrative_only_backfills_structured_conclusion():
    """issue-219：仅传叙述 result_text（无结构化字段）时，服务端回填 conclusion/issue_summary，
    保证归档结构化产出非空（否则详情页「处理记录与答复结论」为空）。"""
    import json
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "已回复 Issue #3 并归档为终态"})
    assert r.status_code == 200
    assert _task_status() == "completed"
    with db_lock:
        row = db.cursor().execute("SELECT result_text FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    d = json.loads(row[0])
    assert d["conclusion"] == "已回复 Issue #3 并归档为终态"
    assert d["actions"] == []
    assert d["next_step"] in ("", None)
    assert d["issue_summary"] == "已回复 Issue #3 并归档为终态"

def test_t10_structured_conclusion_preferred_over_narrative():
    """结论回填优先级：显式 conclusion 优先，不因同时传 result_text 被覆盖。"""
    import json
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "叙述兜底", "conclusion": "显式结论"})
    assert r.status_code == 200
    with db_lock:
        row = db.cursor().execute("SELECT result_text FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    d = json.loads(row[0])
    assert d["conclusion"] == "显式结论"

from src.domains.mgmt.auth import grape_account_db

@pytest.fixture(autouse=True, scope="module")
def _restore_shared_db_env():
    """混跑污染修复（D46/S68）：模块级私有库 env 全程不恢复——本文件跑完后，
    后续任何按 env 重开连接的导入/reload 全部错开共享测试库（实测混跑
    no such table / locked 族）。用例结束后恢复 conftest 的共享库路径。
    本文件自身用例在 fixture 生效前已绑定各自连接，不受影响。"""
    yield
    os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")


# ===== Issue #4362：finish artifacts 闸门端到端 + run 反查端点 =====

def test_t11_artifact_gate_409_end_to_end(monkeypatch):
    """空产物 + 节点声明 required → 真正走 self_complete_task 的 409 分支。"""
    from src.domains.runtime.routes import tasks as tasks_mod
    _seed_task("running")
    monkeypatch.setattr(tasks_mod, "_issue_scene_cfg_for_task", lambda rk, iid: {
        "fallback": False,
        "nodes": [{"id": "vod", "artifacts": {"enforce": True,
                                              "required": ["branch", "commit"]}}]})
    monkeypatch.setattr(tasks_mod, "_run_gate_readback", lambda tid, rk, arts: {
        "run_id": "", "generation": 0, "commit_message": "", "pr_body": ""})
    r = _post_complete(_session_token(), {
        "result_text": "x", "client_version": "9.9.9", "artifacts": []})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "artifact_required"
    assert set(detail["missing"]) == {"branch", "commit"}
    assert _task_status() == "running"  # 未收尾


def test_t12_runs_status_reverse_lookup(monkeypatch):
    """GET /api/runs/{run_id}：Spec D2 字段（takeover_session_id/events{seq,type,agent}/
    commits{sha,branch}/artifacts）与 run_id→event 反查链路。"""
    import json
    from src.domains.runtime.engine.run_identity import dumps_event_payload
    _seed_task("running")
    arts = ["PR #12", "commit abcdef1234"]
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id=?", (REPO, "#1"))
        c.execute("UPDATE agent_tasks SET run_id=?, generation=?, issue_id=?, result_text=? "
                  "WHERE id=?", ("runxyz", 1, "#1",
                                 json.dumps({"artifacts": arts}), TASK))
        c.execute("INSERT INTO events (repo_key, event_type, issue_id, payload, agent_type, status) "
                  "VALUES (?,?,?,?,?,?)",
                  (REPO, "a2a_event", "#1",
                   dumps_event_payload({"run_id": "runxyz", "generation": 1}),
                   "vod", "completed"))
        db.commit()
    try:
        r = _client.get("/api/runs/runxyz",
                        headers={"Authorization": f"Bearer {_session_token()}"})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["run_id"] == "runxyz" and d["generation"] == 1
        assert "takeover_session_id" in d
        assert d["artifacts"] == arts
        assert d["commits"] == [{"sha": "abcdef1234", "branch": ""}]
        assert d["pull_requests"] == [{"number": 12}]
        assert d["events"] and all(
            {"seq", "type", "agent"} <= set(e) for e in d["events"])
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM events WHERE repo_key=? AND issue_id=?",
                                (REPO, "#1"))
            db.commit()


def test_t13_runs_status_unknown_run_404_string_code():
    r = _client.get("/api/runs/nope_run",
                    headers={"Authorization": f"Bearer {_session_token()}"})
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "run_not_found"
