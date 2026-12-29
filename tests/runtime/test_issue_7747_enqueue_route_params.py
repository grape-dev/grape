"""Issue #7747: enqueue_task 路由缺参回退场景池 / 结构化错误码回归。"""
import json

import pytest

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:test/issue7747"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/issue7747%'")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test/issue7747%'")
        db.commit()


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    yield
    _clean()


def _append_event():
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=_REPO, event_type="a2a_event", title="issue7747",
        issue_id="#7747", source="a2a", agent_type="coding", actor="tester",
        summary="issue7747", payload={}, status="running")


def _event_row(seq):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, result, failure_info FROM events WHERE seq=?", (seq,))
        return c.fetchone()


def test_enqueue_missing_route_falls_back_to_scene_pool(monkeypatch):
    from src.domains.runtime.engine import engine_select, queue_starve, service

    monkeypatch.setattr(engine_select, "get_scene_pool_engine_ids",
                        lambda *a, **k: "[7, 8]")
    monkeypatch.setattr(service, "_enqueue_explicit_pool_reachability_gate",
                        lambda *a, **k: "skipped")
    monkeypatch.setattr(queue_starve, "should_gate", lambda *a, **k: False)

    tid = service.enqueue_task(
        agent_session_id="sess-7747", runtime_id=0, prompt="p",
        repo_key=_REPO, agent_type="coding", issue_id="#7747",
        env_extra={"GRAPE_SCENE_ID": "scene-7747",
                   "GRAPE_SERVER_URL": "http://biz.7747"})
    assert tid
    task = service.get_task(tid)
    assert task["pool_agent_type"] == "coding"
    assert json.loads(task["pool_engine_ids"]) == [7, 8]
    assert task["pool_engine_source"] == "scene"


def test_enqueue_missing_route_without_scene_pool_raises_structured(monkeypatch):
    from src.domains.runtime.engine import engine_select, service

    monkeypatch.setattr(engine_select, "get_scene_pool_engine_ids",
                        lambda *a, **k: None)

    with pytest.raises(service.DispatchRouteError) as ei:
        service.enqueue_task(
            agent_session_id="sess-7747b", runtime_id=0, prompt="p",
            repo_key=_REPO, agent_type="coding", issue_id="#7747",
            env_extra={"GRAPE_SCENE_ID": "scene-7747-none"})
    assert ei.value.error_code == service.DISPATCH_ROUTE_MISSING
    assert "确定路由 D3" in str(ei.value)


def test_pipeline_records_structured_dispatch_error_not_create_task_failed(monkeypatch):
    from src.domains.runtime.engine import engine_select, local_claimer
    from src.domains.runtime.pipeline import event_pipeline as ep

    seq = _append_event()
    monkeypatch.setattr(ep, "_skip_dispatch_for_takeover", lambda *a, **k: False)
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)
    monkeypatch.setattr(local_claimer, "_local_direct_engine_ids", lambda: [])
    monkeypatch.setattr(engine_select, "get_scene_pool_engine_ids",
                        lambda *a, **k: None)

    tid = ep._enqueue_pipeline_task(
        _REPO, seq, "coding", "opencode", "", {"type": "a2a_event"},
        skill_id=0, skill_path="", runtime_id=0, issue_id="#7747",
        scene_id="scene-7747-none")
    assert tid == ""
    row = _event_row(seq)
    assert row[0] == "failed"
    assert row[1].startswith("[DISPATCH_ROUTE_MISSING]"), row[1]
    fi = json.loads(row[2] or "{}")
    assert fi.get("error_code") == "DISPATCH_ROUTE_MISSING", fi
    assert fi.get("error_code") != "CREATE_TASK_FAILED"

def test_explicit_runtime_id_direct_dispatch_preserved(monkeypatch):
    from src.domains.runtime.engine import queue_starve, service

    monkeypatch.setattr(service, "_enqueue_explicit_pool_reachability_gate",
                        lambda *a, **k: "skipped")
    monkeypatch.setattr(queue_starve, "should_gate", lambda *a, **k: False)

    tid = service.enqueue_task(
        agent_session_id="sess-7747-direct", runtime_id=5, prompt="p",
        repo_key=_REPO, agent_type="coding", issue_id="#7747",
        env_extra={"GRAPE_SERVER_URL": "http://biz.7747"})
    task = service.get_task(tid)
    assert task["runtime_id"] == 5
    assert not (task["pool_agent_type"] or "")


def test_pool_route_with_runtime_zero_preserved(monkeypatch):
    from src.domains.runtime.engine import queue_starve, service

    monkeypatch.setattr(service, "_enqueue_explicit_pool_reachability_gate",
                        lambda *a, **k: "skipped")
    monkeypatch.setattr(queue_starve, "should_gate", lambda *a, **k: False)

    tid = service.enqueue_task(
        agent_session_id="sess-7747-pool", runtime_id=0, pool_agent_type="coding",
        prompt="p", repo_key=_REPO, agent_type="coding", issue_id="#7747",
        pool_engine_ids="[7, 8]",
        env_extra={"GRAPE_SERVER_URL": "http://biz.7747"})
    task = service.get_task(tid)
    assert task["runtime_id"] == 0
    assert task["pool_agent_type"] == "coding"
    assert json.loads(task["pool_engine_ids"]) == [7, 8]


def test_fallback_writes_back_filtered_pool_ids(monkeypatch):
    from src.domains.runtime.engine import queue_starve, service

    monkeypatch.setattr(service, "_enqueue_explicit_pool_reachability_gate",
                        lambda *a, **k: "skipped")
    monkeypatch.setattr(queue_starve, "should_gate", lambda *a, **k: False)

    tid = service.enqueue_task(
        agent_session_id="sess-7747-filter", runtime_id=0, prompt="p",
        repo_key=_REPO, agent_type="coding", issue_id="#7747",
        pool_engine_ids="[0, -2, 5, 5, 9]",
        env_extra={"GRAPE_SERVER_URL": "http://biz.7747"})
    task = service.get_task(tid)
    assert json.loads(task["pool_engine_ids"]) == [5, 9]
    assert task["pool_agent_type"] == "coding"


def test_negative_runtime_id_rejected_as_structured_error(monkeypatch):
    from src.domains.runtime.engine import service

    with pytest.raises(service.EnqueueParamError) as ei:
        service.enqueue_task(
            agent_session_id="sess-7747-neg", runtime_id=-3, prompt="p",
            repo_key=_REPO, agent_type="coding", issue_id="#7747",
            env_extra={"GRAPE_SERVER_URL": "http://biz.7747"})
    assert ei.value.error_code == service.ENQUEUE_PARAM_INVALID


def test_empty_agent_type_with_scene_pool_raises_route_missing(monkeypatch):
    from src.domains.runtime.engine import engine_select, service

    def _should_not_query(*a, **k):
        raise AssertionError("scene pool must not select an engine when agent_type is empty")

    monkeypatch.setattr(engine_select, "get_scene_pool_engine_ids", _should_not_query)

    with pytest.raises(service.DispatchRouteError) as ei:
        service.enqueue_task(
            agent_session_id="sess-7747-noagent", runtime_id=0, prompt="p",
            repo_key=_REPO, agent_type="", issue_id="#7747",
            env_extra={"GRAPE_SCENE_ID": "scene-7747",
                       "GRAPE_SERVER_URL": "http://biz.7747"})
    assert ei.value.error_code == service.DISPATCH_ROUTE_MISSING


def test_redispatch_structured_error_skips_create_task_failure_metric(monkeypatch):
    from fastapi import HTTPException

    from src.domains.runtime.engine import service
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.routes import events as routes_events

    seq = _append_event()
    metric_calls = []

    def _raise(**kwargs):
        raise service.DispatchRouteError("runtime_id or pool_agent_type is required")

    monkeypatch.setattr(service, "enqueue_task", _raise)
    monkeypatch.setattr(ep, "record_create_task_failure",
                        lambda *a, **k: metric_calls.append((a, k)))

    with pytest.raises(HTTPException) as ei:
        routes_events._enqueue_task_verified(
            seq, agent_session_id="sess-7747-red", runtime_id=0,
            event_seq=seq, issue_id="#7747", repo_key=_REPO,
            agent_type="", skill="", prompt="p", cwd="/tmp",
            env_extra={}, skill_path="", skill_id=0)
    assert ei.value.status_code == 409
    assert metric_calls == []
    row = _event_row(seq)
    assert row[0] == "failed"
    assert row[1].startswith("[DISPATCH_ROUTE_MISSING]")
    fi = json.loads(row[2] or "{}")
    assert fi.get("error_code") == "DISPATCH_ROUTE_MISSING", fi
