from __future__ import annotations

import json

import pytest

from src.domains.runtime.event_store import append_event, find_event_by_seq
from src.domains.runtime.routes.webhook import (
    _a2a_guard_skip_response,
    _a2a_skip_response,
    _duplicate_a2a_skip_response,
)
from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:issue8488/contract"
REPO = "issue8488/contract"
ISSUE = "8488"


def _body(resp):
    return json.loads(resp.body)


def _seed_event(agent="coding", status="running", key="", payload=None):
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title=f"A2A: {agent}",
        issue_id=f"#{ISSUE}", source="a2a", agent_type=agent,
        summary=f"A2A: → {agent}",
        payload=payload if payload is not None else {
            "issue_number": ISSUE, "context": "issue-8488 handoff"},
        status=status, scene_id="default",
        idempotency_key=key)


@pytest.fixture(autouse=True)
def _clean():
    def _wipe():
        with db_lock:
            c = db.cursor()
            for table in ("agent_tasks", "events", "event_skipped",
                          "event_active_guard", "issue", "managed_repos"):
                try:
                    c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
                except Exception:
                    pass
            try:
                c.execute(
                    "INSERT INTO managed_repos "
                    "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                    (REPO_KEY, "issue8488", "contract", REPO))
            except Exception:
                pass
            try:
                c.execute(
                    "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title) "
                    "VALUES (0,'',?,?,?)", (REPO_KEY, ISSUE, "A2A 受理契约"))
            except Exception:
                pass
            db.commit()
        try:
            from src.domains.mgmt.pipeline_config import invalidate_scene_cache
            invalidate_scene_cache()
        except Exception:
            pass
    _wipe()
    yield
    _wipe()


def _assert_metadata(data, seq, status, key):
    for target in (data, data.get("detail") or {}, data.get("details") or {}):
        assert target.get("existing_seq") == seq, data
        assert target.get("existing_status") == status, data
        assert target.get("idempotency_key") == key, data


def test_duplicate_a2a_echoes_existing_metadata():
    seq = _seed_event(agent="coding", status="running", key="existing-8488")
    resp = _duplicate_a2a_skip_response("coding", REPO_KEY, seq)
    data = _body(resp)
    _assert_metadata(data, seq, "running", "existing-8488")
    assert data["accepted"] is False
    assert data["acceptance_status"] == "rejected"


def test_active_dispatch_echoes_existing_metadata():
    seq = _seed_event(agent="coding", status="running", key="existing-8488")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("src.api.a2a_dispatch_guard.record_skip", lambda *a, **k: None)
        mp.setattr("src.api.a2a_dispatch_guard.detect_dispatch_storm",
                   lambda *a, **k: None)
        resp = _a2a_guard_skip_response(
            REPO_KEY, ISSUE, "coding", "default", "active_dispatch",
            {"seq": seq, "status": "running"}, idempotency_key="request-fallback")
    data = _body(resp)
    assert resp.status_code == 200, data
    _assert_metadata(data, seq, "running", "existing-8488")
    assert data["accepted"] is True
    assert data["acceptance_status"] == "accepted"


def test_conflict_409_echoes_existing_metadata():
    seq = _seed_event(agent="coding", status="running", key="existing-8488")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("src.api.a2a_dispatch_guard.record_skip", lambda *a, **k: None)
        mp.setattr("src.api.a2a_dispatch_guard.detect_dispatch_storm",
                   lambda *a, **k: None)
        resp = _a2a_guard_skip_response(
            REPO_KEY, ISSUE, "coding", "default", "cross_channel_active",
            {"seq": seq, "status": "running"}, idempotency_key="request-fallback")
    data = _body(resp)
    assert resp.status_code == 409, data
    _assert_metadata(data, seq, "running", "existing-8488")
    assert data["accepted"] is False
    assert data["acceptance_status"] == "rejected"


def test_idempotent_hit_echoes_existing_metadata():
    from src.domains.runtime.routes.webhook import _a2a_idempotent_hit_response
    seq = _seed_event(agent="coding", status="running", key="existing-8488")
    existing = find_event_by_seq(REPO_KEY, seq)
    resp = _a2a_idempotent_hit_response(
        existing, agent_name="coding", source_seq=7,
        idempotency_key="request-fallback")
    data = _body(resp)
    _assert_metadata(data, seq, "running", "existing-8488")
    assert data["accepted"] is True
    assert data["acceptance_status"] == "accepted"


def test_skip_response_mirrors_idempotency_key_into_details():
    resp = _a2a_skip_response(
        "not_in_scene", agent="coding", status="skipped", status_code=409,
        detail={"agent": "coding", "conflict_reason": "not_in_scene"},
        idempotency_key="request-key-8488")
    data = _body(resp)
    assert data["idempotency_key"] == "request-key-8488", data
    assert data["detail"]["idempotency_key"] == "request-key-8488", data
    assert data["details"]["idempotency_key"] == "request-key-8488", data


def test_endpoint_success_returns_accepted_contract_fields(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.domains.runtime.routes import webhook
    monkeypatch.setattr(
        webhook, "run_a2a_dispatch",
        lambda repo_key, seq, agent, *a, **k: {
            "status": "ok", "seq": seq, "agent": agent})
    client = TestClient(app)
    resp = client.post("/api/a2a", json={
        "agent": "issue",
        "payload": {"repository": REPO, "account": REPO,
                    "issue_number": ISSUE, "context": "issue-8488 accept"},
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["accepted"] is True, data
    assert data["acceptance_status"] == "accepted", data
    assert data["seq"] > 0, data
    assert data["event_seq"] == data["seq"], data
    assert data["handoff_result"] == "ok", data


def test_endpoint_timeout_returns_accepted_unconfirmed(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.domains.runtime.a2a_dispatch import A2ADispatchTimeout
    from src.domains.runtime.routes import webhook

    def _timeout(*a, **k):
        raise A2ADispatchTimeout("agent/handoff dispatch timed out after 1s")

    monkeypatch.setattr(webhook, "run_a2a_dispatch", _timeout)
    client = TestClient(app)
    resp = client.post("/api/a2a", json={
        "agent": "issue",
        "payload": {"repository": REPO, "account": REPO,
                    "issue_number": ISSUE, "context": "issue-8488 timeout"},
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["accepted"] is True, data
    assert data["acceptance_status"] == "accepted_unconfirmed", data
    assert data["seq"] > 0, data
    assert data["event_seq"] == data["seq"], data
    assert data["handoff_result"] == "ok", data
    hint = data.get("hint") or ""
    assert "--timeout" in hint, data
    assert "a2a status" in hint and "/api/a2a/status" in hint, data
    assert str(data["seq"]) in hint, data
    row = find_event_by_seq(REPO_KEY, data["seq"])
    assert row and row["status"] == "running", row
