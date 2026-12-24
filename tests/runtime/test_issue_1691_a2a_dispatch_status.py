"""Issue #1691：A2A handoff 成功响应可读 seq 与下游派发状态。

公开行为 seam：成功派发（派发结果 seq>0）响应带 `event`（seq/status/agent/issue_id），
与幂等/排队响应同口径；`status=failed` 或派发结果 `seq=0`（事件已置 failed）不补 event。
"""
import asyncio
import os

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from src.domains.runtime.routes import webhook
from src.domains.runtime.routes.webhook import (
    A2AHandoffBody,
    _a2a_event_payload,
    _augment_a2a_dispatch_response,
    a2a_endpoint,
)


def test_a2a_event_payload_unifies_fields():
    assert _a2a_event_payload(42, "running", "qa", "#1691") == {
        "seq": 42, "status": "running", "agent": "qa", "issue_id": "#1691"}
    assert _a2a_event_payload(7, "queued", "qa", "#1", "2026-11-09") == {
        "seq": 7, "status": "queued", "agent": "qa", "issue_id": "#1",
        "created_at": "2026-11-09"}


def test_augment_adds_event_on_success():
    out = _augment_a2a_dispatch_response(
        {"status": "ok", "seq": 42, "agent": "qa"}, "qa", "1691")
    assert out["event"] == {"seq": 42, "status": "running", "agent": "qa",
                            "issue_id": "#1691"}


def test_augment_keeps_existing_event():
    existing = {"seq": 7, "status": "queued", "agent": "qa", "issue_id": "#1"}
    out = _augment_a2a_dispatch_response(
        {"status": "ok", "seq": 7, "agent": "qa", "event": existing}, "qa", "1")
    assert out["event"] is existing


def test_augment_echoes_failed_event_and_zero_seq_as_not_dispatched():
    # Issue #7247：已创建事件（seq>0）派发失败 → 回显 event_seq 与 event，
    # 并标 dispatch_outcome=dispatched_failed。
    failed = _augment_a2a_dispatch_response(
        {"status": "failed", "seq": 9, "agent": "qa"}, "qa", "1")
    assert failed["event_seq"] == 9
    assert failed["dispatch_outcome"] == "dispatched_failed"
    assert failed["event"]["seq"] == 9 and failed["event"]["status"] == "failed"
    # 无事件（seq=0）→ not_dispatched，且不带 event_seq / event。
    zero = _augment_a2a_dispatch_response(
        {"status": "failed", "seq": 0, "agent": "qa"}, "qa", "1")
    assert zero["dispatch_outcome"] == "not_dispatched"
    assert "event_seq" not in zero and "event" not in zero


def _patch_success_path(monkeypatch, dispatch_result):
    from src.domains.runtime.a2a_repo_scope import RepoKeyResolution
    monkeypatch.setattr(
        webhook, "_resolve_a2a_repo_scope",
        lambda repository: RepoKeyResolution(
            repository="grape-dev/grape", candidates=("gitcode:grape-dev/grape",),
            repo_key="gitcode:grape-dev/grape", resolved=True,
            resolution_source="managed_repos"))
    monkeypatch.setattr(webhook, "_authorize_a2a",
                        lambda request, repo_key: {"user_id": 1, "username": "u"})
    monkeypatch.setattr(webhook, "_a2a_repo_fallback_check", lambda repo_key, hint: "ok")
    monkeypatch.setattr(webhook, "_a2a_register_repo", lambda repo_key: None)
    monkeypatch.setattr(webhook, "_issue_exists_in_db", lambda repo_key, issue_number: True)
    monkeypatch.setattr(webhook, "_scene_node_check",
                        lambda repo_key, issue_number, agent_name: {"in_scene": True})
    monkeypatch.setattr(webhook, "run_a2a_dispatch",
                        lambda *a, **kw: dict(dispatch_result))
    import src.api.session_store as session_store
    import src.domains.runtime.event_store as event_store
    monkeypatch.setattr(session_store, "is_agent_enabled", lambda repo_key, agent: True)
    monkeypatch.setattr(event_store, "append_event", lambda **kw: 42)


def test_endpoint_success_response_carries_event_status(monkeypatch):
    _patch_success_path(monkeypatch, {"status": "ok", "seq": 42, "agent": "qa"})
    body = A2AHandoffBody(agent="qa", payload={
        "repository": "grape-dev/grape", "account": "u",
        "issue_number": "1691", "context": "review"})
    out = asyncio.run(a2a_endpoint(None, body, None))
    assert out["seq"] == 42
    assert out["event"] == {"seq": 42, "status": "running", "agent": "qa",
                            "issue_id": "#1691"}


def test_endpoint_failed_dispatch_echoes_event_seq(monkeypatch):
    # Issue #7247：派发失败但事件已创建 → 响应带 event_seq / dispatch_outcome。
    _patch_success_path(monkeypatch, {"status": "failed", "seq": 42, "agent": "qa",
                                      "error": "no available engine"})
    body = A2AHandoffBody(agent="qa", payload={
        "repository": "grape-dev/grape", "account": "u",
        "issue_number": "1691", "context": "review"})
    out = asyncio.run(a2a_endpoint(None, body, None))
    assert out["status"] == "failed"
    assert out["event_seq"] == 42
    assert out["dispatch_outcome"] == "dispatched_failed"
    assert out["event"]["seq"] == 42 and out["event"]["status"] == "failed"


def test_endpoint_zero_seq_failure_is_not_dispatched(monkeypatch):
    """无事件（seq=0）→ not_dispatched，不补 event.status=running。"""
    _patch_success_path(monkeypatch, {"status": "failed", "seq": 0, "agent": "qa"})
    body = A2AHandoffBody(agent="qa", payload={
        "repository": "grape-dev/grape", "account": "u",
        "issue_number": "1691", "context": "review"})
    out = asyncio.run(a2a_endpoint(None, body, None))
    assert out["seq"] == 0
    assert out["dispatch_outcome"] == "not_dispatched"
    assert "event" not in out and "event_seq" not in out