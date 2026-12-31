from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_8479.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest
from fastapi.testclient import TestClient

from src.api.db_setup import init_database
from src.api.main import app
from src.kernel.auth_sdk import auth_token
from src.kernel.session_manager import db, db_lock

init_database()

REPO = "gitcode:test8479/repo"
ISSUE_ID = "#8479"
EV_SEQ = 8479001
TASK = "t_8479_complete"
FLAG_ENV = "GRAPE_TASKS_COMPLETE_TERMINAL_CONVERGE"
_client = TestClient(app)


def _purge():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM event_active_guard WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 't_8479_%'")
        db.commit()


@pytest.fixture(autouse=True)
def _isolate():
    _purge()
    yield
    _purge()


def _seed(task_id=TASK, seq=EV_SEQ, *, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, agent_type, issue_id, "
            "scene_id, created_at) VALUES (?, ?, 'a2a_event', ?, 'coding', ?, 'scene-8479', "
            "datetime('now'))",
            (seq, REPO, status, ISSUE_ID),
        )
        c.execute(
            "INSERT INTO event_active_guard (repo_key, issue_id, agent_type, seq) "
            "VALUES (?, ?, 'coding', ?)",
            (REPO, ISSUE_ID, seq),
        )
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "prompt, status, self_reported, result_text, event_seq, issue_id, started_at) "
            "VALUES (?, 'sess-8479', 0, ?, 'coding', 'p', ?, 0, '', ?, '', datetime('now'))",
            (task_id, REPO, status, seq),
        )
        db.commit()
    return auth_token.issue_session_token(
        session_key=task_id, repo_key=REPO, agent_type="coding")


def _task_row(task_id=TASK):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, self_reported, result_text FROM agent_tasks WHERE id=?",
            (task_id,),
        ).fetchone()


def _event_row(seq=EV_SEQ):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result, structured_output, completed_at FROM events WHERE seq=?",
            (seq,),
        ).fetchone()


def _guard_count(seq=EV_SEQ):
    with db_lock:
        return db.cursor().execute(
            "SELECT COUNT(*) FROM event_active_guard WHERE seq=?", (seq,)
        ).fetchone()[0]


def _active_event_seqs():
    from src.domains.runtime import public as runtime_public

    return {
        int(row[0])
        for row in runtime_public.a2a_active_event_rows(
            REPO, ISSUE_ID, ("running", "dispatched")
        )
    }


def _post_complete(token, payload=None):
    return _client.post(
        "/api/tasks/complete",
        json={
            "result_text": "已完成实现",
            "actions": ["commit"],
            "conclusion": "已完成 #8479",
            "artifacts": ["PR #1"],
            "issue_summary": "已完成 #8479",
            **(payload or {}),
        },
        headers={"Authorization": f"Bearer {token}"},
    )


def test_tasks_complete_confirms_terminal_and_releases_active_guard(monkeypatch):
    monkeypatch.setenv(FLAG_ENV, "1")
    token = _seed()

    resp = _post_complete(token)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "completed"
    assert body["pending_finalize"] is False
    assert body["self_reported"] is True
    task = _task_row()
    assert task[0] == "completed"
    assert task[1] == 1
    event = _event_row()
    assert event[0] == "completed"
    assert event[3], "事件终态必须写入 completed_at"
    assert json.loads(event[2])["conclusion"] == "已完成 #8479"
    assert _guard_count() == 0
    assert EV_SEQ not in _active_event_seqs()


def test_duplicate_complete_is_idempotent_without_rewriting_terminal(monkeypatch):
    monkeypatch.setenv(FLAG_ENV, "1")
    token = _seed()
    assert _post_complete(token).status_code == 200
    before = _event_row()

    again = _post_complete(token, {"result_text": "重复自报"})

    assert again.status_code == 200, again.text
    assert again.json()["already"] is True
    assert _task_row()[0] == "completed"
    after = _event_row()
    assert after[:3] == before[:3]
    assert after[3] == before[3]


def test_flag_off_keeps_legacy_pending_finalize_behavior(monkeypatch):
    monkeypatch.delenv(FLAG_ENV, raising=False)
    token = _seed()

    resp = _post_complete(token)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "running"
    assert resp.json()["pending_finalize"] is True
    assert _task_row()[0] == "running"
    assert _event_row()[0] == "running"
    assert _guard_count() == 1


@pytest.mark.parametrize(
    "status,exit_code,event_status",
    [
        ("failed", 1, "failed"),
        ("cancelled", -1, "cancelled"),
        ("timeout_failed", -1, "failed"),
    ],
)
def test_confirm_primitive_maps_abnormal_terminal_status(
    monkeypatch, status, exit_code, event_status
):
    from src.domains.runtime.engine import service

    monkeypatch.setenv(FLAG_ENV, "1")
    _seed()
    out = service.confirm_task_self_complete_terminal(
        TASK, result_text="异常终态收敛", status=status, exit_code=exit_code
    )
    assert out["converged"] is True
    assert _task_row()[0] == status
    event = _event_row()
    assert event[0] == event_status
    assert event[3]
    assert _guard_count() == 0

def _patch_dispatch(monkeypatch, *, default_next="issue"):
    import src.api.session_store as session_store
    import src.domains.mgmt.pipeline_config as pipeline_config
    import src.domains.runtime.a2a_dispatch as dispatch
    import src.domains.runtime.event_store as event_store

    state = {"stage": "coding"}
    events = []

    def _transition(scene_id, agent_type, repo_key=""):
        return {
            "node": {"id": agent_type, "skill": f"{agent_type}-cli",
                     "auto_advance": True},
            "next_node": {"id": default_next, "skill": f"{default_next}-cli"},
            "next_id": default_next,
            "next_role": default_next,
            "terminal": False,
            "handoff": "a2a",
        }

    def _set_stage(repo_key, issue_id, st, owner, **kw):
        state["stage"] = st

    def _append(**kwargs):
        events.append({"agent_type": kwargs.get("agent_type"),
                       "payload": kwargs.get("payload")})
        return 8479100 + len(events)

    monkeypatch.setattr(session_store, "get_issue_stage",
                        lambda repo_key, issue_id: {"stage": state["stage"]})
    monkeypatch.setattr(session_store, "get_issue_scene",
                        lambda repo_key, issue_id: ("scene-8479", 0))
    monkeypatch.setattr(session_store, "set_issue_stage", _set_stage)
    monkeypatch.setattr(pipeline_config, "get_pipeline_transition", _transition)
    monkeypatch.setattr(event_store, "append_event", _append)
    monkeypatch.setattr(dispatch, "run_a2a_dispatch",
                        lambda repo_key, seq, next_role, evt, **kw:
                        {"status": "ok", "seq": seq})
    return events, state


def test_next_hop_with_flag_on_dispatches_only_explicit_hop(monkeypatch):
    monkeypatch.setenv(FLAG_ENV, "1")
    events, state = _patch_dispatch(monkeypatch)
    token = _seed()
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET issue_id=? WHERE id=?", (ISSUE_ID, TASK))
        db.commit()

    resp = _post_complete(token, {"next_hop": "qa"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "completed"
    assert resp.json().get("next_hop", {}).get("ok") is True
    assert [e["agent_type"] for e in events] == ["qa"], events
    assert state["stage"] == "qa"
    assert _task_row()[0] == "completed"
    assert _event_row()[0] == "completed"
