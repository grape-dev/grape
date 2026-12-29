"""Issue #7640：a2a status 与 handoff 409 existing_seq 同源。

覆盖验收：
- status 并入 dispatch 层在途记录（含非 a2a 事件），409 的 existing_seq 可按同一
  seq 在 status 中命中；
- 在途条目透出 target agent / status / created_at / observed_head_sha；
- 409 冲突响应附带既有执行的 observed_head_sha。
"""
from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_7640_a2a.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

import pytest  # noqa: E402

from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

init_database()

REPO_KEY = "gitcode:owner/repo"
REPO = "owner/repo"
ISSUE = "7640"
HEAD_SHA = "0123456789abcdef0123456789abcdef01234567"


def _clean():
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    invalidate_scene_cache()
    with db_lock:
        c = db.cursor()
        for table in ("events", "event_skipped", "event_active_guard",
                      "managed_repos", "issue", "devops_pipeline_scene"):
            c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (REPO_KEY, "owner", "repo", REPO))
        db.commit()


@pytest.fixture()
def client():
    _clean()
    from fastapi.testclient import TestClient
    from src.api.main import app
    return TestClient(app)


def _append_event(event_type: str, agent: str, status: str, payload: dict) -> int:
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO_KEY, event_type=event_type, title=f"{event_type}: {agent}",
        issue_id=f"#{ISSUE}", source="a2a", agent_type=agent,
        summary=f"{event_type}: {agent}", payload=payload, status=status)


def _claim_guard(agent: str, seq: int):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO event_active_guard (repo_key, issue_id, agent_type, seq, created_at) "
            "VALUES (?,?,?,?,?)",
            (REPO_KEY, f"#{ISSUE}", agent, seq, "2026-12-21 00:00:00"))
        db.commit()


class TestStatusIncludesDispatchInflight:
    def test_issue_dimension_hits_non_a2a_inflight_seq(self, client):
        seq = _append_event("issue_updated", "issue", "running",
                            {"_review_head_sha": HEAD_SHA})
        _claim_guard("issue", seq)

        resp = client.get("/api/a2a/status", params={
            "repository": REPO, "issue": ISSUE})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["found"] is True, data
        entry = next(e for e in data["events"] if e["seq"] == seq)
        assert entry["dispatch_inflight"] is True
        assert entry["event_type"] == "issue_updated"
        assert entry["agent"] == "issue"
        assert entry["observed_head_sha"] == HEAD_SHA
        assert entry["created_at"]

    def test_event_dimension_hits_non_a2a_inflight_seq(self, client):
        seq = _append_event("issue_updated", "coding", "dispatched",
                            {"_review_head_sha": HEAD_SHA})

        resp = client.get("/api/a2a/status", params={
            "repository": REPO, "event": str(seq)})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["found"] is True, data
        assert [e["seq"] for e in data["events"]] == [seq]
        assert data["events"][0]["observed_head_sha"] == HEAD_SHA

    def test_a2a_event_exposes_observed_head(self, client):
        seq = _append_event("a2a_event", "qa", "running",
                            {"_review_head_sha": HEAD_SHA})

        resp = client.get("/api/a2a/status", params={
            "repository": REPO, "issue": ISSUE})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        entry = next(e for e in data["events"] if e["seq"] == seq)
        assert entry["dispatch_inflight"] is False
        assert entry["observed_head_sha"] == HEAD_SHA


class TestGuardSkipResponseCarriesHead:
    def test_cross_channel_active_409_carries_existing_seq_and_head(self):
        from src.domains.runtime.routes.webhook import _a2a_guard_skip_response

        seq = _append_event("issue_updated", "issue", "running",
                            {"_review_head_sha": HEAD_SHA})
        resp = _a2a_guard_skip_response(
            REPO_KEY, ISSUE, "coding", "default", "cross_channel_active",
            {"seq": seq, "agent": "issue", "status": "running",
             "event_type": "issue_updated", "created_at": "2026-12-21 00:00:00"})
        assert resp.status_code == 409, resp.body
        body = json.loads(resp.body)
        assert body["detail"]["existing_seq"] == seq
        assert body["observed_head_sha"] == HEAD_SHA
        assert body["detail"]["observed_head_sha"] == HEAD_SHA
        assert body["details"]["observed_head_sha"] == HEAD_SHA