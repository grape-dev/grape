from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_4811_a2a.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

import pytest

from src.api.db_setup import init_database
from src.domains.runtime.routes.webhook import (
    _a2a_guard_skip_response,
    _a2a_skip_response,
)
from src.kernel.session_manager import db, db_lock

init_database()

REPO_KEY = "gitcode:owner/repo"
REPO = "owner/repo"
ISSUE = "5"


def _clean():
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    invalidate_scene_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM event_skipped WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO_KEY,))
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (REPO_KEY, "owner", "repo", REPO))
        db.commit()


def _bind_issue_scene(scene_id: str, nodes: list):
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, scene_id) "
            "VALUES (0,'',?,?,?)", (REPO_KEY, ISSUE, scene_id))
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active) "
            "VALUES (?,?,?,?,1)", (scene_id, scene_id, REPO_KEY, json.dumps(nodes)))
        db.commit()
    invalidate_scene_cache()


@pytest.fixture()
def client():
    _clean()
    from fastapi.testclient import TestClient
    from src.api.main import app
    return TestClient(app)


def _body(agent="coding", key="", context="Issue #4811 契约测试"):
    body = {
        "agent": agent,
        "payload": {
            "repository": REPO,
            "account": REPO,
            "issue_number": ISSUE,
            "pr_number": "",
            "context": context,
        },
    }
    if key:
        body["idempotency_key"] = key
    return body


def _envelope_of(resp):
    return json.loads(resp.body)


def _assert_no_summary(data):
    text = json.dumps(data, ensure_ascii=False)
    assert "len=" not in text, data
    assert "sha256" not in text.lower(), data


class TestFailureEnvelope:
    def test_not_in_scene_409_envelope(self):
        resp = _a2a_skip_response(
            "not_in_scene", agent="coding", status="skipped", status_code=409,
            detail={"agent": "coding", "conflict_reason": "not_in_scene"},
            details={"conflict_reason": "not_in_scene", "valid_targets": ["issue"],
                     "agent": "coding"},
            retryable=False, queue=False,
            extra={"message": "agent 'coding' is not accepted by the current scene"})
        data = _envelope_of(resp)
        assert resp.status_code == 409
        assert data["code"] == 409
        assert data["reason_code"] == "agent_not_in_scene"
        assert data["retryable"] is False
        assert data["queue"] is False
        assert data["details"]["conflict_reason"] == "not_in_scene"
        assert data["details"]["valid_targets"] == ["issue"]
        assert data["message"]
        _assert_no_summary(data)
        node = _envelope_of(_a2a_skip_response(
            "not_in_scene", agent="coding", status="skipped", status_code=409,
            reason_code="node_disabled",
            detail={"agent": "coding", "conflict_reason": "node_disabled"}))
        assert node["reason_code"] == "node_disabled"

    def test_downstream_running_is_queueable_hint(self):
        resp = _a2a_guard_skip_response(
            REPO_KEY, ISSUE, "coding", "default", "downstream_running",
            {"seq": 7, "agent": "qa", "status": "running"})
        data = _envelope_of(resp)
        assert data["skipped"] == "downstream_running"
        assert data["reason_code"] == "downstream_running"
        assert data["retryable"] is True
        assert data["queue"] is True, "可排队场景仅提示 queue=true"
        assert data["queued"] is False, "queue=true 不得触发隐式调度"
        assert data["details"]["existing_seq"] == 7
        assert "queue=true" in data["message"]
        _assert_no_summary(data)

    def test_active_dispatch_is_idempotent_success(self):
        resp = _a2a_guard_skip_response(
            REPO_KEY, ISSUE, "coding", "default", "active_dispatch",
            {"seq": 8, "status": "running"})
        data = _envelope_of(resp)
        assert resp.status_code == 200, data
        assert data["ok"] is True
        assert data["handoff_result"] == "ok"
        assert data["already_dispatched"] is True
        assert data["idempotent"] is True
        assert data["existing_seq"] == 8
        assert data["existing_status"] == "running"
        assert data["reason_code"] == "already_dispatched"
        assert data["retryable"] is False
        assert data["queue"] is False
        assert "not" in data["message"].lower() and "retry" in data["message"].lower()
        _assert_no_summary(data)

    def test_duplicate_key_is_idempotent_success(self):
        resp = _a2a_guard_skip_response(
            REPO_KEY, ISSUE, "coding", "default", "duplicate_key",
            {"seq": 9, "status": "completed", "created_at": "2026-01-01 00:00:00"})
        data = _envelope_of(resp)
        assert resp.status_code == 200
        assert data["ok"] is True
        assert data["handoff_result"] == "ok"
        assert data["already_dispatched"] is True
        assert data["existing_seq"] == 9
        assert data["existing_status"] == "completed"
        assert data["retryable"] is False
        assert data["queue"] is False
        assert "skipped" not in data
        _assert_no_summary(data)

    def test_cross_scene_duplicate_handoff_envelope(self):
        resp = _a2a_skip_response("duplicate_handoff", agent="vod",
                                  detail={"target_node": "vod"})
        data = _envelope_of(resp)
        assert resp.status_code == 200, data
        assert data["reason_code"] == "duplicate_handoff"
        assert data["retryable"] is True
        assert data["queue"] is False
        _assert_no_summary(data)

    def test_500_endpoint_envelope(self, client, monkeypatch):
        import src.domains.runtime.routes.webhook as wh

        def _boom(*a, **k):
            raise RuntimeError("boom-4811")

        monkeypatch.setattr(wh, "_scene_node_check", _boom)
        r = client.post("/api/a2a", json=_body())
        assert r.status_code == 500, r.text
        data = r.json()
        assert data["code"] == 500
        assert data["reason_code"] == "processing_failed"
        assert data["retryable"] is True
        assert data["queue"] is False
        assert data["details"]["fingerprint"]
        assert data["handoff_result"] == "failed"
        _assert_no_summary({k: v for k, v in data.items() if k != "message"})

    def test_real_scene_node_check_returns_409(self, client):
        _bind_issue_scene("scene-4811-empty", [])
        r = client.post("/api/a2a", json=_body(agent="coding"))
        assert r.status_code == 409, r.text
        data = r.json()
        assert data["code"] == 409
        assert data["skipped"] == "not_in_scene"
        assert data["reason_code"] == "agent_not_in_scene"
        assert data["conflict_reason"] == "not_in_scene"
        assert data["retryable"] is False
        assert data["queue"] is False
        assert data["details"]["agent"] == "coding"
        assert data["details"]["conflict_reason"] == "not_in_scene"
        assert data["details"]["valid_targets"] == []
        assert data["handoff_result"] == "rejected"
        assert data["message"]
        _assert_no_summary(data)


class TestStatusMultiDimension:
    def test_idempotency_key_only_without_agent_or_issue(self, client):
        r = client.post("/api/a2a", json=_body(key="task-4811:qa"))
        seq = r.json()["seq"]
        assert seq > 0
        s = client.get("/api/a2a/status", params={
            "repository": REPO, "idempotency_key": "task-4811:qa"})
        assert s.status_code == 200, s.text
        data = s.json()
        assert data["found"] is True, data
        assert seq in [e["seq"] for e in data["events"]]
        assert data["events"][0]["agent"] == "coding"
        assert data["events"][0]["status"]

    def test_event_dimension(self, client):
        r = client.post("/api/a2a", json=_body(key="task-4811:event"))
        seq = r.json()["seq"]
        s = client.get("/api/a2a/status", params={
            "repository": REPO, "event": str(seq)})
        assert s.status_code == 200, s.text
        data = s.json()
        assert data["found"] is True, data
        assert data["event"] == seq
        assert [e["seq"] for e in data["events"]] == [seq]
        assert data["events"][0]["agent"] == "coding"

    def test_issue_dimension_lists_all_events_without_agent(self, client):
        from src.domains.runtime.event_store import append_event
        r = client.post("/api/a2a", json=_body(key="task-4811:issue"))
        seq = r.json()["seq"]
        qa_seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id=f"#{ISSUE}", source="a2a", agent_type="qa",
            summary="A2A: → qa", payload={"issue_number": ISSUE},
            status="running")
        s = client.get("/api/a2a/status", params={
            "repository": REPO, "issue": ISSUE})
        assert s.status_code == 200, s.text
        data = s.json()
        assert data["found"] is True, data
        seqs = {e["seq"] for e in data["events"]}
        assert {seq, qa_seq}.issubset(seqs), data
        agents = {e["agent"] for e in data["events"]}
        assert {"coding", "qa"}.issubset(agents), data

    def test_missing_query_dimension_is_400(self, client):
        s = client.get("/api/a2a/status", params={"repository": REPO})
        assert s.status_code == 400, s.text
        data = s.json()
        assert data["reason_code"] == "missing_query"
        assert data["code"] == 400
        assert data["retryable"] is True
        assert data["queue"] is False
        assert data["detail"]["reason_code"] == "missing_query"

    def test_invalid_issue_not_ignored_when_event_given(self, client):
        s = client.get("/api/a2a/status", params={
            "repository": REPO, "event": "1", "issue": "bad issue!"})
        assert s.status_code == 400, s.text
        assert s.json()["reason_code"] == "invalid_issue"
