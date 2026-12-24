from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_5148_a2a.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

import pytest
from starlette.requests import Request

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.routes.webhook import (
    _cross_pipeline_handoff,
    a2a_status_endpoint,
)

init_database()

REPO = "gitcode:org/test-5148"
REPOSITORY = "org/test-5148"

_ACTIVITY_TABLES = ("issue", "events", "devops_pipeline_scene",
                    "event_active_guard", "managed_repos")


@pytest.fixture(autouse=True)
def _clean():
    def _wipe():
        with db_lock:
            c = db.cursor()
            for _t in _ACTIVITY_TABLES:
                c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
            c.execute(
                "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES (?,?,?,?)", (REPO, "org", "test-5148", REPOSITORY))
            db.commit()

    _wipe()
    yield
    _wipe()


def _set_issue(number, scene_id="source-scene"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', ?)",
            (REPO, number, scene_id))
        db.commit()


def _set_scene(scene_id, nodes):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active) "
            "VALUES (?,?,?,?,1)", (scene_id, scene_id, REPO, json.dumps(nodes)))
        db.commit()


def _status(repository=REPOSITORY, event=None, issue=None):
    req = Request({"type": "http", "method": "GET", "headers": [], "path": "/api/a2a/status"})
    return a2a_status_endpoint(
        req, repository=repository, event=str(event or ""),
        issue_number=str(issue or ""), agent="", idempotency_key="", issue="",
        user=None)


def _cross_success(issue_number=5148):
    _set_issue(issue_number)
    _set_scene("target-scene", [
        {"id": "vod", "skill": "vod-skill"},
        {"id": "issue", "skill": "issue-skill"},
        {"id": "coding", "skill": "coding-cli"},
    ])
    carried = {"source_issue_number": issue_number, "rating": "ready"}
    result = _cross_pipeline_handoff(
        REPO, str(issue_number), "target-scene", "vod",
        carried, "", None, "Issue #5148 cross-pipeline", REPOSITORY, REPOSITORY)
    assert result["ok"] is True, result
    return result["response"]


def _cli_downstream(response: dict) -> dict:
    event = response.get("event")
    if isinstance(event, dict) and event.get("status"):
        return {"seq": response.get("seq"), "status": str(event.get("status"))}
    return {"seq": response.get("seq"), "status": "unknown",
            "warning": "event not found via /api/a2a/status yet"}


def test_just_created_cross_pipeline_response_carries_event():
    response = _cross_success()
    assert response["status"] == "ok"
    assert response["cross_pipeline"] is True
    seq = response["seq"]
    assert seq > 0
    event = response.get("event")
    assert isinstance(event, dict)
    assert event["seq"] == seq
    assert event["status"] == "running"
    assert event["agent"] == "vod"
    assert event["issue_id"] == "#5148"

    downstream = _cli_downstream(response)
    assert downstream["status"] == "running"
    assert "warning" not in downstream


def test_created_event_is_queryable_after_delay():
    response = _cross_success()
    seq = response["seq"]

    data = _status(event=seq)
    assert data["found"] is True
    assert data["event"] == seq
    assert seq in [e["seq"] for e in data["events"]]
    assert data["events"][0]["status"] != "unknown"


def test_truly_missing_seq_stays_not_found():
    response = _cross_success()
    assert response["seq"] > 0
    missing_seq = int(response["seq"]) + 1000000

    data = _status(event=missing_seq)
    assert data["found"] is False
    assert data["events"] == []
