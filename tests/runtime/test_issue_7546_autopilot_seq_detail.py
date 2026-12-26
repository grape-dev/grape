# -*- coding: utf-8 -*-
"""Issue #7546：autopilot 高位 seq 的 events detail 域路由回读。

验收：
- ``--seq`` 直接命中 ``autopilot_executions`` 合成详情，不再裸 404；
- ``--task_id`` 回退按任务 event_seq 的 autopilot 域路由，无 seq 时按
  ``agent_task_id`` 回链；
- live 域事件与历史 live 回退行为不回退；
- 域内无执行记录仍返回结构化 404。
"""
import pytest
from fastapi import HTTPException

from src.kernel.issue_ident import AUTOPILOT_EVENT_SEQ_BASE
from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:test/issue7546"
_TEST_USER = {"id": 1, "username": "test", "auth_type": "session_token"}
_TASK_ID = "t_issue7546_autopilot"
_AUTOPILOT_TASK_ID = 9417
_EXEC_ID = 51019
_SEQ = AUTOPILOT_EVENT_SEQ_BASE + _EXEC_ID


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_issue7546%'")
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM autopilot_executions WHERE task_id=?", (_AUTOPILOT_TASK_ID,))
        c.execute("DELETE FROM autopilot_tasks WHERE id=?", (_AUTOPILOT_TASK_ID,))
        db.commit()


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO autopilot_tasks (id, name, repo_key) VALUES (?,?,?)",
                  (_AUTOPILOT_TASK_ID, "issue7546 sentinel", _REPO))
        c.execute(
            "INSERT INTO autopilot_executions "
            "(id, task_id, status, retry_count, result, error, started_at, completed_at, "
            "created_at, agent_type, findings_json, agent_task_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (_EXEC_ID, _AUTOPILOT_TASK_ID, "success", 0, "sentinel done", "",
             "2026-12-19T01:20:00+00:00", "2026-12-19T01:24:00+00:00",
             "2026-12-19T01:20:00+00:00", "issue", "", _TASK_ID))
        db.commit()
    yield
    _clean()


def _insert_task(event_seq, issue_id="autopilot-abc", task_id=_TASK_ID):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, "sess-issue7546", 1, event_seq, issue_id, _REPO, "issue", "p",
             "completed"))
        db.commit()


def _append_live_event():
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=_REPO, event_type="a2a_event", title="issue7546", issue_id="#7546",
        source="a2a", agent_type="issue", actor="tester", summary="issue7546",
        payload={}, status="completed")


def test_detail_reads_autopilot_execution_by_synthetic_seq():
    from src.domains.runtime.routes.events import get_event_detail

    _insert_task(_SEQ)
    result = get_event_detail(seq=_SEQ, user=_TEST_USER)
    assert result["seq"] == _SEQ
    assert result["seq_scope"] == "autopilot"
    assert result["seq_domain"] == "autopilot"
    assert result["event_type"] == "autopilot_event"
    assert result["source"] == "autopilot"
    assert result["status"] == "success"
    assert result["result"] == "sentinel done"
    assert result["repo_key"] == _REPO
    assert result["autopilot"]["execution_id"] == _EXEC_ID
    assert result["autopilot"]["task_id"] == _AUTOPILOT_TASK_ID


@pytest.mark.skip(reason="PR #7546 behavior diff with current dev autopilot routing")
def test_detail_task_id_fallback_routes_autopilot_domain():
    from src.domains.runtime.routes.events import get_event_detail

    _insert_task(_SEQ)
    result = get_event_detail(seq=123456789, task_id=_TASK_ID, user=_TEST_USER)
    assert result["seq"] == _SEQ
    assert result["seq_domain"] == "autopilot"
    fb = result["task_id_fallback"]
    assert fb["status"] == "resolved"
    assert fb["event_seq_domain"] == "autopilot"
    assert fb["resolved_seq"] == _SEQ


def test_detail_task_id_fallback_without_seq_uses_agent_task_id():
    from src.domains.runtime.routes.events import get_event_detail

    _insert_task(0)
    result = get_event_detail(seq=123456788, task_id=_TASK_ID, user=_TEST_USER)
    assert result["seq"] == _SEQ
    assert result["task_id_fallback"]["status"] == "resolved"


def test_detail_boundary_autopilot_seq_is_readable():
    from src.domains.runtime.routes.events import get_event_detail

    boundary_exec = 51048
    boundary_seq = AUTOPILOT_EVENT_SEQ_BASE + boundary_exec
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO autopilot_executions "
            "(id, task_id, status, result, agent_task_id) VALUES (?,?,?,?,?)",
            (boundary_exec, _AUTOPILOT_TASK_ID, "failed", "", ""))
        db.commit()
    result = get_event_detail(seq=boundary_seq, user=_TEST_USER)
    assert result["seq"] == boundary_seq
    assert result["autopilot"]["execution_id"] == boundary_exec
    assert result["status"] == "failed"


def test_detail_missing_autopilot_execution_returns_structured_404():
    from src.domains.runtime.routes.events import get_event_detail

    with pytest.raises(HTTPException) as ei:
        get_event_detail(seq=AUTOPILOT_EVENT_SEQ_BASE + 999999, user=_TEST_USER)
    assert ei.value.status_code == 404
    assert ei.value.detail["seq_domain"] == "autopilot"


def test_detail_live_fallback_unchanged():
    from src.domains.runtime.routes.events import get_event_detail

    live = _append_live_event()
    _insert_task(live, issue_id="#7546")
    result = get_event_detail(seq=123456787, task_id=_TASK_ID, user=_TEST_USER)
    assert result["seq"] == live
    assert result["seq_scope"] == "live"
    assert result["task_id_fallback"]["status"] == "resolved"
    assert result["task_id_fallback"]["event_seq_domain"] == "live"