"""任务自报完成端点测试（issue-45-task-complete-endpoint-design.md + Issue #3604）。

覆盖：会话 token 自动定位（T1）、跨会话显式 task_id 越权（T2）/ repo 作用域（T3）、
JWT 用户维度（T4 正/T5 反）、终态幂等（T6）、未认证（T7）、结构化组装（T8-T10）、
Issue #3604：显式 task_id 一致寻址（T11）、双会话并发互不串写（T12）、
重复自报 already 幂等（T13）、overwrite CAS 冲正（T14 成功/T15 冲突/T16 非终态）。
"""

import os

import sys

import uuid

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_task_complete.db")

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import json

import pytest

from fastapi.testclient import TestClient

from src.kernel.auth_sdk import auth_token

from src.api.main import app

from src.kernel.auth_sdk.jwt_utils import create_access_token

from src.kernel.session_manager import db, db_lock

from src.domains.mgmt.user import db as user_db

from src.domains.mgmt.auth import grape_account_db

from src.api.db_setup import init_database

init_database()

REPO = "gitcode:o/r"

TASK = "t_complete_test"

TASK_B = "t_complete_test_b"

EV_SEQ = 3604001

_client = TestClient(app)

@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM session_api_tokens WHERE id LIKE 'test_%' OR id LIKE 'sess_%' OR session_key LIKE 'test_%'")
        c.execute("DELETE FROM api_tokens WHERE user_id IN (SELECT id FROM grape_accounts WHERE username LIKE 'test_%' OR username LIKE 'tc_%')")
        c.execute("DELETE FROM agent_tasks WHERE id IN (?,?)", (TASK, TASK_B))
        c.execute("DELETE FROM events WHERE seq=?", (EV_SEQ,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM session_api_tokens WHERE id LIKE 'test_%' OR id LIKE 'sess_%' OR session_key LIKE 'test_%'")
        c.execute("DELETE FROM api_tokens WHERE user_id IN (SELECT id FROM grape_accounts WHERE username LIKE 'test_%' OR username LIKE 'tc_%')")
        c.execute("DELETE FROM agent_tasks WHERE id IN (?,?)", (TASK, TASK_B))
        c.execute("DELETE FROM events WHERE seq=?", (EV_SEQ,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO,))
        db.commit()

def _seed_task(status="running", task_id=TASK, self_reported=0, result_text="", event_seq=None):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, prompt, status, "
            "self_reported, result_text, event_seq) "
            "VALUES (?, 'sess', 1, ?, 'vod', 'p', ?, ?, ?, ?)",
            (task_id, REPO, status, self_reported, result_text, event_seq),
        )
        db.commit()

def _seed_event(seq=EV_SEQ, structured_output=""):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, summary, actor, "
            "payload, agent_type, runtime, skill, status, created_at, started_at, structured_output) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),datetime('now'),?)",
            (seq, REPO, "issue_opened", "webhook", "#1", "t", "s", "", "{}",
             "vod", "opencode", "vod-cli", "running", structured_output))
        db.commit()

def _session_token(repo=REPO, session_key=TASK) -> str:
    return auth_token.issue_session_token(session_key=session_key, repo_key=repo, agent_type="vod")

def _task_status(task_id=TASK) -> str:
    with db_lock:
        r = db.cursor().execute("SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        return r[0] if r else None

def _task_result_text(task_id=TASK) -> str:
    with db_lock:
        r = db.cursor().execute("SELECT result_text FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        return r[0] if r else None

def _audit_rows(event_type="task_result_overwritten", task_id=TASK):
    """查询审计链（mgmt 域 audit_logs）中本任务相关的冲正留痕行。"""
    from src.domains.mgmt.auth.audit import db as _adb, db_lock as _alock
    with _alock:
        rows = _adb.cursor().execute(
            "SELECT seq, event_type, detail FROM audit_logs "
            "WHERE event_type=? AND detail LIKE ? ORDER BY seq DESC",
            (event_type, f'%"{task_id}"%')).fetchall()
    return rows

def _finalize(task_id=TASK):
    """模拟引擎流结束收敛（单信号设计：自报记录结论，流结束定案终态）。"""
    from src.domains.runtime.engine.service import finalize_by_stream_end
    return finalize_by_stream_end(task_id, "", 0)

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
    body = r.json()
    # 单信号：自报记录权威结论，终态由引擎流结束(finalize_by_stream_end)定案
    assert body["status"] == "running"
    assert body["pending_finalize"] is True
    assert _task_status() == "running"
    assert _finalize(TASK) is True
    assert _task_status() == "completed"

def test_t2_foreign_session_cannot_target_other_task():
    """Issue #3604：会话 A 携带会话 B 的 task_id 调用 complete → 403，B 状态与 result 不变。"""
    _seed_task("running")
    tok = _session_token(session_key="t_another")  # 会话 A 的 token（session_key != B 的任务）
    # body.task_id 优先寻址 B 的任务 → 归属校验拒绝（不再忽略 body.task_id 按 session_key 派生）
    r = _post_complete(tok, {"task_id": TASK, "result_text": "A 的越权结论"})
    assert r.status_code == 403
    assert _task_status() == "running"
    assert _task_result_text() == ""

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
    assert r.json()["status"] == "running"  # 单信号：自报记录，流结束定案
    assert _finalize(TASK) is True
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
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "已回复 Issue #3 并归档为终态"})
    assert r.status_code == 200
    assert r.json()["status"] == "running"  # 单信号：自报记录，流结束定案
    with db_lock:
        row = db.cursor().execute("SELECT result_text FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    d = json.loads(row[0])
    assert d["conclusion"] == "已回复 Issue #3 并归档为终态"
    assert d["actions"] == []
    assert d["next_step"] in ("", None)
    assert d["issue_summary"] == "已回复 Issue #3 并归档为终态"

def test_t10_structured_conclusion_preferred_over_narrative():
    """结论回填优先级：显式 conclusion 优先，不因同时传 result_text 被覆盖。"""
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "叙述兜底", "conclusion": "显式结论"})
    assert r.status_code == 200
    with db_lock:
        row = db.cursor().execute("SELECT result_text FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    d = json.loads(row[0])
    assert d["conclusion"] == "显式结论"

def test_t19_verdict_receipt_persists_structured_verdict():
    """Issue #6926：qa 完成回执可经真实 POST /api/tasks/complete 写入结构化 verdict，
    供 qa_gate 作为权威取值（而非仅私有组装函数）。"""
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "审查通过", "conclusion": "审查通过",
                            "verdict": "pass"})
    assert r.status_code == 200
    d = json.loads(_task_result_text())
    assert d["verdict"] == "pass", d
    assert d["conclusion"] == "审查通过"


def test_t20_no_verdict_keeps_legacy_receipt_shape():
    """未显式给出 verdict 时回执结构不变，不落 verdict 键（旧调用方零影响）。"""
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "已完成"})
    assert r.status_code == 200
    d = json.loads(_task_result_text())
    assert "verdict" not in d, d


def test_t11_body_task_id_matching_session_key_works():
    """Issue #3604：body.task_id 与会话 token 的 session_key 一致时正常工作（显式寻址）。"""
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"task_id": TASK, "result_text": "显式指定自己的任务"})
    assert r.status_code == 200
    assert r.json()["status"] == "running"
    assert "显式指定自己的任务" in _task_result_text()
    assert _finalize(TASK) is True
    assert _task_status() == "completed"

def test_t12_dual_session_complete_no_cross_write():
    """Issue #3604 回归：双会话并发 complete 互不串写；A 携 B 的 task_id 被拒且 B 不变。"""
    _seed_task("running", task_id=TASK)
    _seed_task("running", task_id=TASK_B)
    tok_a = _session_token(session_key=TASK)
    tok_b = _session_token(session_key=TASK_B)
    # 会话 A 试图用显式 task_id 串写会话 B 的任务 → 403，B 保持原状
    r = _post_complete(tok_a, {"task_id": TASK_B, "result_text": "A 的越权结论"})
    assert r.status_code == 403
    assert _task_status(TASK_B) == "running"
    assert _task_result_text(TASK_B) == ""
    # 各自 complete 自己的任务（显式 task_id 寻址）
    ra = _post_complete(tok_a, {"task_id": TASK, "result_text": "A 的结论"})
    rb = _post_complete(tok_b, {"task_id": TASK_B, "result_text": "B 的结论"})
    assert ra.status_code == 200
    assert rb.status_code == 200
    assert "A 的结论" in _task_result_text(TASK)
    assert "B 的结论" in _task_result_text(TASK_B)
    # B 已有结论后再次越权 → 403，B 的结论不被冲掉
    r2 = _post_complete(tok_a, {"task_id": TASK_B, "result_text": "A 的越权结论2"})
    assert r2.status_code == 403
    assert "B 的结论" in _task_result_text(TASK_B)

def test_t13_duplicate_self_report_already_keeps_old_result():
    """Issue #3604：重复 complete 幂等 already:true，旧 result_text 不被静默改动。"""
    _old = json.dumps({"actions": [], "conclusion": "首次结论", "artifacts": [],
                       "next_step": "", "issue_summary": "首次"}, ensure_ascii=False)
    _seed_task("running", self_reported=1, result_text=_old)
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "第二次的结论"})
    assert r.status_code == 200
    assert r.json().get("already") is True
    assert _task_status() == "running"
    assert _task_result_text() == _old

def test_t14_overwrite_cas_success_syncs_event():
    """Issue #3604：overwrite=true 且 expected_result_text 匹配 → 覆盖任务与关联 event。"""
    _old = json.dumps({"actions": [], "conclusion": "首次结论", "artifacts": [],
                       "next_step": "", "issue_summary": "首次"}, ensure_ascii=False)
    _seed_task("completed", self_reported=1, result_text=_old, event_seq=EV_SEQ)
    _seed_event(structured_output=_old)
    tok = _session_token()
    r = _post_complete(tok, {"overwrite": True, "expected_result_text": _old,
                             "conclusion": "冲正后的结论", "issue_summary": "冲正 | 摘要"})
    assert r.status_code == 200
    body = r.json()
    assert body.get("overwritten") is True
    assert body["status"] == "completed"
    assert json.loads(_task_result_text())["conclusion"] == "冲正后的结论"
    with db_lock:
        row = db.cursor().execute(
            "SELECT structured_output, result FROM events WHERE seq=?", (EV_SEQ,)).fetchone()
    assert json.loads(row[0])["conclusion"] == "冲正后的结论"
    assert json.loads(row[1])["conclusion"] == "冲正后的结论"

def test_t15_overwrite_conflict_409_keeps_storage():
    """Issue #3604：expected_result_text 不匹配 → 409，任务与 event 存储不变。"""
    _old = json.dumps({"actions": [], "conclusion": "首次结论", "artifacts": [],
                       "next_step": "", "issue_summary": "首次"}, ensure_ascii=False)
    _seed_task("completed", self_reported=1, result_text=_old, event_seq=EV_SEQ)
    _seed_event(structured_output=_old)
    tok = _session_token()
    r = _post_complete(tok, {"overwrite": True, "expected_result_text": "过期的旧值",
                             "conclusion": "基于过期值的冲正"})
    assert r.status_code == 409
    assert _task_result_text() == _old
    with db_lock:
        row = db.cursor().execute(
            "SELECT structured_output FROM events WHERE seq=?", (EV_SEQ,)).fetchone()
    assert row[0] == _old

def test_t16_overwrite_non_terminal_409():
    """Issue #3604：非终态（running）任务不允许 CAS 覆盖 → 409，存储不变。"""
    _old = json.dumps({"actions": [], "conclusion": "首次结论", "artifacts": [],
                       "next_step": "", "issue_summary": "首次"}, ensure_ascii=False)
    _seed_task("running", self_reported=1, result_text=_old)
    tok = _session_token()
    r = _post_complete(tok, {"overwrite": True, "expected_result_text": _old,
                             "conclusion": "对运行中任务的冲正"})
    assert r.status_code == 409
    assert _task_result_text() == _old
    assert _task_status() == "running"

def test_t17_overwrite_success_writes_audit_row():
    """PR !2663 QA C3：冲正成功必须落审计——detail 只放 task_id/旧值摘要，不带新结果全文。"""
    _old = json.dumps({"actions": [], "conclusion": "首次结论", "artifacts": [], "next_step": "",
                       "issue_summary": "首次"}, ensure_ascii=False)
    _seed_task("completed", self_reported=1, result_text=_old, event_seq=EV_SEQ)
    _seed_event(structured_output=_old)
    tok = _session_token()
    _before = len(_audit_rows())
    r = _post_complete(tok, {"overwrite": True, "expected_result_text": _old,
                             "conclusion": "冲正后的结论", "issue_summary": "冲正 | 摘要"})
    assert r.status_code == 200
    rows = _audit_rows()
    assert len(rows) == _before + 1, "overwrite 冲正成功后必须新增恰好一条审计行"
    detail = json.loads(rows[0][2])
    assert detail["task_id"] == TASK
    assert detail["old_result_text_summary"].startswith("{")
    assert "首次结论" in detail["old_result_text_summary"]
    # 脱敏口径：审计行不得携带新结果全文/摘要（只有旧值摘要 + task_id 两个键）
    assert set(detail.keys()) == {"task_id", "old_result_text_summary"}
    assert "冲正后的结论" not in rows[0][2]

def test_t18_overwrite_conflict_writes_no_audit_row():
    """PR !2663 QA C3：CAS 冲突（409）没有发生写操作，不得留冲正审计行。"""
    _old = json.dumps({"actions": [], "conclusion": "首次结论", "artifacts": [], "next_step": "",
                       "issue_summary": "首次"}, ensure_ascii=False)
    _seed_task("completed", self_reported=1, result_text=_old, event_seq=EV_SEQ)
    _seed_event(structured_output=_old)
    tok = _session_token()
    _before = len(_audit_rows())
    r = _post_complete(tok, {"overwrite": True, "expected_result_text": "过期的旧值",
                             "conclusion": "基于过期值的冲正"})
    assert r.status_code == 409
    assert len(_audit_rows()) == _before, "冲突路径未发生写操作，不应新增审计行"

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
