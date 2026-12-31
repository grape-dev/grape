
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
    from src.domains.mgmt.auth.audit import db as _adb, db_lock as _alock
    with _alock:
        rows = _adb.cursor().execute(
            "SELECT seq, event_type, detail FROM audit_logs "
            "WHERE event_type=? AND detail LIKE ? ORDER BY seq DESC",
            (event_type, f'%"{task_id}"%')).fetchall()
    return rows

def _finalize(task_id=TASK):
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
    assert body["status"] == "running"
    assert body["pending_finalize"] is True
    assert _task_status() == "running"
    assert _finalize(TASK) is True
    assert _task_status() == "completed"

def test_t2_foreign_session_cannot_target_other_task():
    _seed_task("running")
    tok = _session_token(session_key="t_another")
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
    assert r.json()["status"] == "running"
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
        "next_step": "a2a_coding",
        "issue_summary": "已修复 | 待重审",
    })
    assert r.status_code == 200
    with db_lock:
        row = db.cursor().execute("SELECT result_text FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    d = json.loads(row[0])
    assert d["conclusion"] == "已修复待重审"
    assert d["actions"] == ["改代码", "push"]
    assert "PR #1" in d["artifacts"]
    assert d["next_step"] == "a2a_coding"

def test_t9_narrative_only_backfills_structured_conclusion():
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "已回复 Issue #3 并归档为终态"})
    assert r.status_code == 200
    assert r.json()["status"] == "running"
    with db_lock:
        row = db.cursor().execute("SELECT result_text FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    d = json.loads(row[0])
    assert d["conclusion"] == "已回复 Issue #3 并归档为终态"
    assert d["actions"] == []
    assert d["next_step"] in ("", None)
    assert d["issue_summary"] == "已回复 Issue #3 并归档为终态"

def test_t10_structured_conclusion_preferred_over_narrative():
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "叙述兜底", "conclusion": "显式结论"})
    assert r.status_code == 200
    with db_lock:
        row = db.cursor().execute("SELECT result_text FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    d = json.loads(row[0])
    assert d["conclusion"] == "显式结论"

def test_t19_verdict_receipt_persists_structured_verdict():
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "审查通过", "conclusion": "审查通过",
                            "verdict": "pass"})
    assert r.status_code == 200
    d = json.loads(_task_result_text())
    assert d["verdict"] == "pass", d
    assert d["conclusion"] == "审查通过"


def test_t20_no_verdict_keeps_legacy_receipt_shape():
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"result_text": "已完成"})
    assert r.status_code == 200
    d = json.loads(_task_result_text())
    assert "verdict" not in d, d


def test_t11_body_task_id_matching_session_key_works():
    _seed_task("running")
    tok = _session_token()
    r = _post_complete(tok, {"task_id": TASK, "result_text": "显式指定自己的任务"})
    assert r.status_code == 200
    assert r.json()["status"] == "running"
    assert "显式指定自己的任务" in _task_result_text()
    assert _finalize(TASK) is True
    assert _task_status() == "completed"

def test_t12_dual_session_complete_no_cross_write():
    _seed_task("running", task_id=TASK)
    _seed_task("running", task_id=TASK_B)
    tok_a = _session_token(session_key=TASK)
    tok_b = _session_token(session_key=TASK_B)
    r = _post_complete(tok_a, {"task_id": TASK_B, "result_text": "A 的越权结论"})
    assert r.status_code == 403
    assert _task_status(TASK_B) == "running"
    assert _task_result_text(TASK_B) == ""
    ra = _post_complete(tok_a, {"task_id": TASK, "result_text": "A 的结论"})
    rb = _post_complete(tok_b, {"task_id": TASK_B, "result_text": "B 的结论"})
    assert ra.status_code == 200
    assert rb.status_code == 200
    assert "A 的结论" in _task_result_text(TASK)
    assert "B 的结论" in _task_result_text(TASK_B)
    r2 = _post_complete(tok_a, {"task_id": TASK_B, "result_text": "A 的越权结论2"})
    assert r2.status_code == 403
    assert "B 的结论" in _task_result_text(TASK_B)

def test_t13_duplicate_self_report_already_keeps_old_result():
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
    assert set(detail.keys()) == {"task_id", "old_result_text_summary"}
    assert "冲正后的结论" not in rows[0][2]

def test_t18_overwrite_conflict_writes_no_audit_row():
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
    yield
    os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")



def test_t11_artifact_gate_409_end_to_end(monkeypatch):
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
    assert _task_status() == "running"


def test_t12_runs_status_reverse_lookup(monkeypatch):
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
