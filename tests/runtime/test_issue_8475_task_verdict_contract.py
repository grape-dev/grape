from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from fastapi.testclient import TestClient

from src.api.db_setup import init_database
from src.api.main import app
from src.kernel.auth_sdk import auth_token
from src.kernel.session_manager import db, db_lock

init_database()

REPO = "gitcode:i8475/contract"
TASK = "t_i8475_contract"
EVENT_SEQ = 8475001
ISSUE_NUM = 8475
SCENE = "scene-i8475"

CLIENT = TestClient(app)

NODES = [
    {"id": "coding", "tag": "coding", "next": "qa", "handoff": "a2a"},
    {"id": "qa", "tag": "qa", "next": "done", "handoff": "complete"},
]


def _wipe():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TASK,))
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id=?", (REPO, f"#{ISSUE_NUM}"))
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, str(ISSUE_NUM)))
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (SCENE,))
        db.commit()


def setup_function(_fn):
    _wipe()


def teardown_function(_fn):
    _wipe()


def _seed(agent_type="coding", issue_status="processing", issue_stage=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, nodes_json, is_active, repo_key) "
            "VALUES (?, 'i8475', ?, 1, ?)",
            (SCENE, json.dumps(NODES, ensure_ascii=False), REPO),
        )
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, "
            "stage, owner_agent, scene_id) VALUES (0, 'u', ?, ?, 't', ?, ?, ?, ?)",
            (REPO, str(ISSUE_NUM), issue_status, issue_stage or agent_type,
             agent_type, SCENE),
        )
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, summary, "
            "actor, payload, agent_type, skill, status, created_at, started_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),datetime('now'))",
            (EVENT_SEQ, REPO, "a2a_event", "a2a", f"#{ISSUE_NUM}", "t", "A2A: → agent",
             "", json.dumps({"issue_number": ISSUE_NUM}), agent_type, "agent-cli", "running"),
        )
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "prompt, status, issue_id, event_seq, started_at) "
            "VALUES (?, 'sess', 1, ?, ?, 'p', 'running', ?, ?, '2026-12-29T00:00:00+00:00')",
            (TASK, REPO, agent_type, f"#{ISSUE_NUM}", EVENT_SEQ),
        )
        db.commit()


def _token(agent_type="coding"):
    return auth_token.issue_session_token(
        session_key=TASK, repo_key=REPO, agent_type=agent_type)


def _post(payload, agent_type="coding"):
    return CLIENT.post(
        "/api/tasks/complete",
        json=payload,
        headers={"Authorization": f"Bearer {_token(agent_type)}"},
    )


def _task_row():
    with db_lock:
        return db.cursor().execute(
            "SELECT status, self_reported, result_text, errors FROM agent_tasks WHERE id=?",
            (TASK,)).fetchone()


def _event_row():
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result, structured_output, failure_info FROM events WHERE seq=?",
            (EVENT_SEQ,)).fetchone()


def _issue_status():
    with db_lock:
        return db.cursor().execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
            (REPO, str(ISSUE_NUM))).fetchone()[0]


def test_invalid_next_step_rejected_with_field_and_allowed_values():
    _seed()
    r = _post({"result_text": "QA 阻塞", "next_step": "blocked：恢复条件"})
    assert 400 <= r.status_code < 500, r.text
    detail = r.json()["detail"]
    assert detail["field"] == "next_step"
    assert "a2a_coding" in detail["allowed_values"]
    assert "done" in detail["allowed_values"]
    row = _task_row()
    assert row[0] == "running" and row[1] == 0 and (row[2] or "") == ""


def test_unknown_next_step_rejected():
    _seed()
    r = _post({"result_text": "完成", "next_step": "unknown"})
    assert 400 <= r.status_code < 500
    assert r.json()["detail"]["field"] == "next_step"


def test_invalid_verdict_rejected():
    _seed(agent_type="qa")
    r = _post({"result_text": "审查", "next_step": "done", "verdict": "maybe"}, agent_type="qa")
    assert 400 <= r.status_code < 500
    detail = r.json()["detail"]
    assert detail["field"] == "verdict"
    assert "pass" in detail["allowed_values"]
    assert "blocked" in detail["allowed_values"]


def test_qa_empty_verdict_backward_compatible():
    _seed(agent_type="qa")
    r = _post({"result_text": "审查完成", "next_step": "done"}, agent_type="qa")
    assert r.status_code == 200, r.text


def test_blocking_verdict_lands_blocked_and_keeps_reason_and_resume_entry():
    _seed(agent_type="qa")
    r = _post({
        "result_text": "QA 未通过",
        "next_step": "reply_comment",
        "verdict": "blocked",
        "blocked_reason": "2 条 Required 未修复",
        "resume_entry": "issue_reply",
    }, agent_type="qa")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "blocked"
    row = _task_row()
    assert row[0] == "blocked"
    structured = json.loads(row[2])
    assert structured["verdict"] == "blocked"
    assert structured["blocked_reason"] == "2 条 Required 未修复"
    assert structured["resume_entry"] == "issue_reply"
    event = _event_row()
    assert event[0] == "failed"
    ev_out = json.loads(event[2])
    assert ev_out["verdict"] == "blocked"
    assert ev_out["blocked_reason"] == "2 条 Required 未修复"
    assert _issue_status() == "awaiting_input"


def test_fail_verdict_on_complete_task_blocks_pending_review():
    from src.domains.runtime.engine.service import complete_task
    _seed(agent_type="qa")
    payload = json.dumps({
        "actions": ["review"],
        "conclusion": "QA 未通过",
        "next_step": "reply_comment",
        "verdict": "fail",
        "blocked_reason": "存在未修复 Critical",
        "resume_entry": "awaiting_input",
    }, ensure_ascii=False)
    complete_task(TASK, payload, exit_code=0)
    row = _task_row()
    assert row[0] == "blocked"
    assert _event_row()[0] == "failed"
    assert _issue_status() == "awaiting_input"


def test_qa_pass_still_reaches_pending_review():
    from src.domains.runtime.engine.service import finalize_by_stream_end
    _seed(agent_type="qa")
    r = _post({"result_text": "QA 审查通过", "next_step": "done", "verdict": "pass"},
              agent_type="qa")
    assert r.status_code == 200, r.text
    assert finalize_by_stream_end(TASK, "QA 审查通过", 0) is True
    assert _task_row()[0] == "completed"
    assert _issue_status() == "pending_review"