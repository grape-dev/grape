"""Issue #7755：首批 4 函数拆分的 typed 状态契约与行为锚。"""
from __future__ import annotations

import inspect
import typing

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service
from src.domains.runtime.pipeline import redispatch_flow
from src.domains.runtime.routes import events, webhook

REPO = "gitcode:test7755/repo"


@pytest.fixture(autouse=True)
def _clean():
    _wipe()
    yield
    _wipe()


def _wipe():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        db.commit()


def _insert_event(seq, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status) VALUES (?,?,?,?)",
            (seq, REPO, "issue_opened", status))
        db.commit()


def _insert_task(task_id, seq, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, prompt, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?, datetime('now'))",
            (task_id, "sess-7755", 7, seq, "#7755", REPO, "coding", "p", status))
        db.commit()


def _task_status(task_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
    return row[0] if row else None


def _event_status(seq):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
    return row[0] if row else None


def test_split_entries_and_stages_use_typed_single_state():
    groups = [
        (service, service.COMPLETE_TASK_STAGE_FUNCS, service.COMPLETE_TASK_STAGE_HELPERS),
        (service, service.FAIL_TASK_STAGE_FUNCS, service.FAIL_TASK_STAGE_HELPERS),
        (redispatch_flow, redispatch_flow.REDISPATCH_EVENT_STAGE_FUNCS,
         redispatch_flow.REDISPATCH_EVENT_STAGE_HELPERS),
        (webhook, webhook.CROSS_PIPELINE_HANDOFF_STAGE_FUNCS,
         webhook.CROSS_PIPELINE_HANDOFF_STAGE_HELPERS),
    ]
    for mod, stages, helpers in groups:
        for fn in stages + helpers:
            params = list(inspect.signature(fn).parameters.values())
            assert [p.name for p in params] == ["state"], f"{fn.__name__} 入参不合法"
            assert params[0].default is inspect.Parameter.empty
            assert len(inspect.getsource(fn).splitlines()) <= 150, f"{fn.__name__} 超 150 行"
    for entry in (service.complete_task, service.fail_task,
                  redispatch_flow.redispatch_event_impl,
                  events._redispatch_event, webhook._cross_pipeline_handoff):
        assert len(inspect.getsource(entry).splitlines()) <= 80, f"{entry.__name__} 超 80 行"


def test_new_state_containers_are_strict_and_reflectable():
    handoff_required = {
        "repo_key": REPO, "issue_number": "7755", "target_scene_id": "s",
        "target_node": "vod", "carried_context": {}, "target_assignee": "",
        "engine_config": None, "context": "ctx", "repository": "test7755/repo",
        "account": "actor", "source_seq": 0, "guard_state": None, "degraded": None,
        "workspace_strict": "", "queue_requested": False, "queue_explicit": False,
        "issue_sync_anchor": None, "force": False,
    }
    for cls, valid_kwargs, required_name in [
        (service.CompleteTaskState, {
            "task_id": "t", "result_text": "r", "exit_code": 0, "usage": None,
            "revive_from_timeout_failed": False, "task_errors": None}, "task_id"),
        (service.FailTaskState, {
            "task_id": "t", "error": "e", "exit_code": -1, "error_code": "",
            "task_errors": None}, "error"),
        (redispatch_flow.RedispatchEventState, {"seq": 1, "user": {"id": 1}}, "user"),
        (webhook.CrossPipelineHandoffState, handoff_required, "issue_number"),
    ]:
        with pytest.raises(TypeError, match="unexpected keyword"):
            cls(**valid_kwargs, bogus=1)
        with pytest.raises(TypeError, match=required_name):
            cls(**{k: v for k, v in valid_kwargs.items() if k != required_name})
        assert set(typing.get_type_hints(cls)) == set(cls.__slots__)


def test_redispatch_route_only_delegates_to_service(monkeypatch):
    seen = {}

    def _impl(**kwargs):
        seen.update(kwargs)
        return {"task_id": "t-7755"}

    monkeypatch.setattr(redispatch_flow, "redispatch_event_impl", _impl)
    out = events._redispatch_event(
        seq=7755001, user={"id": 1}, clear_self_loop=True, reason="r")
    assert out == {"task_id": "t-7755"}
    assert seen == {
        "seq": 7755001, "local_only": False, "user": {"id": 1},
        "skip_debounce": False, "clear_self_loop": True,
        "reason": "r", "refresh_binding": True,
    }


@pytest.mark.parametrize("status", [
    "cancelled", "completed", "failed", "timeout_failed", "blocked", "queued",
])
def test_fail_task_terminal_idempotency_leaves_event_untouched(status):
    _insert_event(7755010, "running")
    _insert_task(f"t-7755-{status}", 7755010, status)
    service.fail_task(f"t-7755-{status}", "late failure report", exit_code=-1)
    assert _task_status(f"t-7755-{status}") == status
    assert _event_status(7755010) == "running"


@pytest.mark.parametrize("status", ["blocked", "cancelled", "failed"])
def test_complete_task_terminal_guard_leaves_event_untouched(status):
    _insert_event(7755020, "running")
    _insert_task(f"t-7755-c-{status}", 7755020, status)
    service.complete_task(f"t-7755-c-{status}", "late completion report", exit_code=0)
    assert _task_status(f"t-7755-c-{status}") == status
    assert _event_status(7755020) == "running"


def test_handoff_validate_scene_short_circuits_on_missing_scene(monkeypatch):
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.get_pipeline_config",
        lambda *a, **kw: None)
    state = webhook.CrossPipelineHandoffState(
        repo_key=REPO, issue_number="7755", target_scene_id="missing-scene",
        target_node="vod", carried_context={}, target_assignee="",
        engine_config=None, context="ctx", repository="test7755/repo",
        account="actor", source_seq=0, guard_state=None, degraded=None,
        workspace_strict="", queue_requested=False, queue_explicit=False,
        issue_sync_anchor=None, force=False)
    assert webhook._handoff_validate_scene(state) == {
        "ok": False, "error": "target_scene_not_found"}


def test_state_annotations_match_declared_and_optional_values():
    handoff = typing.get_type_hints(webhook.CrossPipelineHandoffState)
    assert handoff["guard_state"] == dict | None
    assert handoff["degraded"] == dict | None
    assert handoff["workspace_strict"] is str
    assert handoff["issue_sync_anchor"] == dict | None
    complete = typing.get_type_hints(service.CompleteTaskState)
    assert complete["usage"] == dict | None
    assert complete["task_errors"] == list | None
    assert complete["task"] == dict | None
    fail = typing.get_type_hints(service.FailTaskState)
    assert fail["task_errors"] == list | None
    assert fail["archived_hint"] == dict | None
    redispatch = typing.get_type_hints(redispatch_flow.RedispatchEventState)
    assert redispatch["_prior_task"] == dict | None
    assert redispatch["seq"] is int


def _handoff_state(**overrides):
    fields = dict(
        repo_key=REPO, issue_number="7755", target_scene_id="s",
        target_node="vod", carried_context={}, target_assignee="",
        engine_config=None, context="ctx", repository="test7755/repo",
        account="actor", source_seq=0, guard_state=None, degraded=None,
        workspace_strict="", queue_requested=False, queue_explicit=False,
        issue_sync_anchor=None, force=False)
    fields.update(overrides)
    return webhook.CrossPipelineHandoffState(**fields)


def test_handoff_validate_scene_short_circuits_on_missing_node(monkeypatch):
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.get_pipeline_config",
        lambda *a, **kw: {"display_name": "S", "nodes": [{"id": "other"}]})
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.scene_exists_in_repo",
        lambda *a, **kw: True)
    state = _handoff_state()
    assert webhook._handoff_validate_scene(state) == {
        "ok": False, "error": "target_scene_missing_node"}
    assert state.target_scene_name == "S"


def test_handoff_duplicate_guard_short_circuits_running_event(monkeypatch):
    monkeypatch.setattr(webhook, "_has_active_a2a_event", lambda *a, **kw: 9)
    monkeypatch.setattr(
        webhook, "_duplicate_a2a_original_refs", lambda *a, **kw: "ref-9")
    state = _handoff_state()
    assert webhook._handoff_duplicate_guard(state) == {
        "ok": False, "error": "duplicate_handoff", "original_event": "ref-9"}


def test_handoff_claim_anchor_short_circuits_duplicate(monkeypatch):
    import src.api.a2a_handoff_anchor as anchor
    monkeypatch.setattr(
        anchor, "claim_issue_sync_anchor",
        lambda *a, **kw: ("duplicate", {"seq": 12}))
    monkeypatch.setattr(anchor, "record_issue_sync_anchor_skip", lambda *a, **kw: None)
    monkeypatch.setattr(
        webhook, "_duplicate_a2a_original_refs", lambda *a, **kw: "ref-12")
    state = _handoff_state(issue_sync_anchor={"key": "k"})
    assert webhook._handoff_claim_anchor(state) == {
        "ok": False, "error": "issue_sync_already_handed_off",
        "existing_seq": 12, "original_event": "ref-12", "issue_sync_key": "k"}


def test_redispatch_missing_event_failure_propagates(monkeypatch):
    from fastapi import HTTPException
    def _raise(seq):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "事件未找到"})
    monkeypatch.setattr(events, "_load_event", _raise)
    with pytest.raises(HTTPException) as exc:
        redispatch_flow.redispatch_event_impl(seq=7755099, user={"id": 1})
    assert exc.value.status_code == 404


def test_redispatch_finalize_success_receipt_marks_reissue(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "src.domains.runtime.event_store.reset_event_terminal",
        lambda seq: calls.append(("reset", seq)))
    monkeypatch.setattr(
        service, "reissue_task_session_token",
        lambda tid, clear_on_failure=False: {"token": "", "snapshot": "snap"})
    monkeypatch.setattr(
        "src.domains.mgmt.public.set_meta_value", lambda k, v: None)
    monkeypatch.setattr(
        events, "_mark_reissue_success", lambda seq: calls.append(("mark", seq)))
    monkeypatch.setattr(
        events, "_redispatch_binding_extra", lambda info, engine_id: {"engine": engine_id})
    monkeypatch.setattr(
        events, "_redispatch_success",
        lambda task_id, event_seq, **kw: {
            "status": "redispatched", "task_id": task_id, "event_seq": event_seq, **kw})
    state = redispatch_flow.RedispatchEventState(
        seq=7755100, user={"username": "u"})
    state._effective_task_id = "t-7755"
    state._effective_engine_id = 7
    state._binding_info = {"binding_source": "snapshot", "effective_skill": "coding"}
    state._prior_task = None
    state.evt = {"seq": 7755100, "repo_key": REPO, "issue_id": "#7755",
                 "agent_type": "coding"}
    stopped, out = redispatch_flow._redispatch_finalize(state)
    assert stopped is True
    assert out["status"] == "redispatched" and out["task_id"] == "t-7755"
    assert out["token_snapshot"] == "snap" and out["engine"] == 7
    assert calls == [("reset", 7755100), ("mark", 7755100)]
