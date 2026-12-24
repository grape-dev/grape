# -*- coding: utf-8 -*-
"""Issue #6617：沙箱任务 event_seq 域校验 + events detail task_id 回退。

覆盖验收：
- 沙箱运行时回写的非 live event_seq 不落库为事件序号，原值另存审计列；
- live event_seq 原样落库；
- autopilot 合成 seq 不在 events 表但属合法命名空间，不被误判；
- events detail 按不存在 seq 查询时，task_id 回退可定位 live 事件；回退失败返回结构化 404。
"""
import json

import pytest
from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:test/issue6617"
_SANDBOX_RUNTIME_ID = 9661701
_TEST_USER = {"id": 1, "username": "test", "auth_type": "session_token"}


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/issue6617%'")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test/issue6617%'")
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (_SANDBOX_RUNTIME_ID,))
        db.commit()


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (id, name, runtime_type, provider) VALUES (?, ?, ?, ?)",
            (_SANDBOX_RUNTIME_ID, "sbx-issue6617", "cloud", "cubesandbox"))
        db.commit()
    yield
    _clean()


def _enqueue(seq, *, event_type="a2a_event", issue_id="#6617"):
    from src.domains.runtime.engine import service
    return service.enqueue_task(
        agent_session_id="sess-issue6617", runtime_id=_SANDBOX_RUNTIME_ID,
        prompt="p", event_seq=seq, issue_id=issue_id, repo_key=_REPO,
        agent_type="coding", event_type=event_type, env_extra={})


def _append_live_event(status="running") -> int:
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=_REPO, event_type="a2a_event", title="issue6617", issue_id="#6617",
        source="a2a", agent_type="coding", actor="tester", summary="issue6617",
        payload={}, status=status)


def test_non_live_seq_is_not_stored_and_original_kept():
    from src.domains.runtime.engine import service

    tid = _enqueue(900044563)
    task = service.get_task(tid)
    assert task["event_seq"] in (0, None), task
    assert task["sandbox_local_seq"] == 900044563, task
    assert task["seq_domain_mismatch"] == "non_live_event_seq", task


def test_live_seq_is_stored_as_is():
    from src.domains.runtime.engine import service

    live = _append_live_event()
    tid = _enqueue(live)
    task = service.get_task(tid)
    assert task["event_seq"] == live, task
    assert task["sandbox_local_seq"] in (None, 0), task
    assert not task["seq_domain_mismatch"], task


def test_autopilot_synthetic_seq_is_exempt():
    from src.domains.runtime.engine import service

    seq = 900000000 + 44563
    tid = _enqueue(seq, event_type="autopilot_event", issue_id="autopilot-abc")
    task = service.get_task(tid)
    assert task["event_seq"] == seq, task
    assert not task["seq_domain_mismatch"], task


def test_failed_snapshot_non_live_seq_is_downgraded():
    """失败快照写入路径与 enqueue 同口径：沙箱目标 + 非 live seq 不落为 event_seq。"""
    from src.domains.runtime.pipeline.event_pipeline import (
        _create_failed_task, db as ep_db, db_lock as ep_db_lock)

    evt = {"type": "a2a_event", "issue_id": "#6617",
           "repository": "gitcode:test/issue6617"}
    _create_failed_task(
        _REPO, 900044563, "coding", "opencode", "coding", "", 0, evt,
        issue_id="#6617", runtime_id=_SANDBOX_RUNTIME_ID)
    with ep_db_lock:
        row = ep_db.cursor().execute(
            "SELECT event_seq, sandbox_local_seq, seq_domain_mismatch "
            "FROM agent_tasks WHERE repo_key=? AND sandbox_local_seq=?",
            (_REPO, 900044563)).fetchone()
    assert row is not None, "failed 快照应落库"
    assert row[0] == 0, row
    assert row[1] == 900044563, row
    assert row[2] == "non_live_event_seq", row


def test_direct_entry_non_live_seq_downgraded_via_pool_engine_ids():
    """direct 写入口与入队同口径：仅由 pool_engine_ids 表达沙箱目标时同样降级。"""
    from src.domains.runtime.pipeline.event_pipeline import (
        _create_direct_task, db as ep_db, db_lock as ep_db_lock)

    evt = {"type": "a2a_event", "issue_id": "#6617",
           "repository": "gitcode:test/issue6617"}
    tid = _create_direct_task(
        _REPO, 900044564, "coding", "opencode", "coding", "", 0, evt,
        issue_id="#6617",
        pool_engine_ids=json.dumps([_SANDBOX_RUNTIME_ID]))
    assert tid, "direct 任务应落库"
    with ep_db_lock:
        row = ep_db.cursor().execute(
            "SELECT event_seq, sandbox_local_seq, seq_domain_mismatch "
            "FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    assert row is not None, "direct 任务应落库"
    assert row[0] == 0, row
    assert row[1] == 900044564, row
    assert row[2] == "non_live_event_seq", row


def _insert_task(task_id, event_seq):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "repo_key, agent_type, prompt, status) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, "sess-issue6617-detail", _SANDBOX_RUNTIME_ID, event_seq,
             _REPO, "coding", "p", "completed"))
        db.commit()


def test_event_detail_falls_back_to_task_event_seq():
    from src.domains.runtime.routes.events import get_event_detail

    live = _append_live_event(status="completed")
    _insert_task("t_issue6617_fallback", live)

    result = get_event_detail(seq=999999999, task_id="t_issue6617_fallback", user=_TEST_USER)
    assert result["seq"] == live, result
    fb = result.get("task_id_fallback") or {}
    assert fb.get("status") == "resolved", result
    assert fb.get("resolved_seq") == live, result


def test_event_detail_missing_task_returns_structured_404():
    from src.domains.runtime.routes.events import get_event_detail

    with pytest.raises(HTTPException) as ei:
        get_event_detail(seq=999999998, task_id="t_issue6617_missing", user=_TEST_USER)
    assert ei.value.status_code == 404
    detail = ei.value.detail
    assert detail.get("task_id_fallback", {}).get("status") == "task_not_found", detail


def test_event_detail_fallback_checks_repo_access_before_exposing(monkeypatch):
    """回退数据与成功分支同口径：无权访问时 403 收口，不暴露 repo_key/resolved_seq。"""
    from src.api import deps as deps_mod
    from src.domains.runtime.routes.events import get_event_detail

    def _denied(user, repo_key):
        raise HTTPException(status_code=403,
                            detail={"code": 403, "message": "No permission to access this repository"})

    monkeypatch.setattr(deps_mod, "check_repo_access", _denied)
    _insert_task("t_issue6617_denied", 0)

    with pytest.raises(HTTPException) as ei:
        get_event_detail(seq=999999997, task_id="t_issue6617_denied", user=_TEST_USER)
    assert ei.value.status_code == 403, ei.value.detail
    assert "task_id_fallback" not in (ei.value.detail or {}), ei.value.detail
