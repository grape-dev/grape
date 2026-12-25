from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_7178_round_dedup.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

import pytest

from src.api.db_setup import init_database
from src.domains.mgmt.auth.grape_account_db import create_grape_account
from src.domains.runtime.event_store import (
    append_event,
    find_event_by_seq,
    link_superseded_by,
    mark_event_superseded,
    prepare_a2a_round_dedup,
)
from src.kernel.session_manager import db, db_lock

init_database()

REPO_KEY = "gitcode:owner/repo"
REPO = "owner/repo"
ISSUE = "7"
USERNAME = "issue7178_t"
_uid = None
_headers = {}


def _jwt_access_token(user_id, username):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version FROM grape_accounts WHERE id=?", (user_id,))
        row = c.fetchone()
    ver = row[0] if row else 0
    return create_access_token(user_id, username, ver)


def setup_module():
    global _uid
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, username FROM grape_accounts WHERE username=?", (USERNAME,))
        row = c.fetchone()
    if row:
        _uid = {"id": row[0], "username": row[1]}
    else:
        acct = create_grape_account(USERNAME, email="", password="pw123",
                                    nickname=USERNAME, email_verified=True)
        assert acct, f"create test user {USERNAME} failed"
        _uid = {"id": acct["id"], "username": acct["username"]}
    _headers["Authorization"] = f"Bearer {_jwt_access_token(_uid['id'], _uid['username'])}"


def teardown_module():
    if _uid:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (_uid["id"],))
            db.commit()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM event_skipped WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (REPO_KEY, "owner", "repo", REPO))
        if _uid:
            c.execute(
                "INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join, is_admin) "
                "VALUES (?,?,1,1)", (_uid["id"], REPO_KEY))
        db.commit()


@pytest.fixture()
def client():
    _clean()
    from fastapi.testclient import TestClient
    from src.api.main import app
    return TestClient(app)


def _running(agent="qa", source_seq=0, status="running"):
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
        issue_id=f"#{ISSUE}", source="a2a", agent_type=agent,
        summary=f"A2A: → {agent}",
        payload={"issue_number": ISSUE, "source_seq": source_seq},
        status=status)


def _payload_of(seq: int) -> dict:
    row = find_event_by_seq(REPO_KEY, seq) or {}
    return json.loads(row.get("payload") or "{}")


def test_same_round_active_event_is_reused():
    first = _running("qa", source_seq=120)
    dedup = prepare_a2a_round_dedup(
        REPO_KEY, f"#{ISSUE}", "qa", {"source_seq": 120})
    assert dedup["reuse_seq"] == first, dedup
    assert dedup["supersede_seqs"] == []


def test_no_source_seq_leaves_legacy_dedup_untouched():
    _running("qa")
    dedup = prepare_a2a_round_dedup(
        REPO_KEY, f"#{ISSUE}", "qa", {"context": "same context"})
    assert dedup["round"] == 0, dedup
    assert dedup["reuse_seq"] == 0, dedup
    assert dedup["supersede_seqs"] == [], dedup


def test_new_round_supersedes_previous_active_event(client):
    old = _running("qa", source_seq=120)
    dedup = prepare_a2a_round_dedup(
        REPO_KEY, f"#{ISSUE}", "qa", {"source_seq": 220})
    assert dedup["reuse_seq"] == 0
    assert dedup["supersede_seqs"] == [old]

    new = _running("qa", source_seq=220)
    assert mark_event_superseded(old, new, reason="new round", allow_active=True)
    assert link_superseded_by(old, new, reason="new round")
    assert _payload_of(old)["superseded_by_seq"] == new

    latest = client.get("/api/a2a/status", headers=_headers,
                        params={"repository": REPO, "issue": ISSUE, "agent": "qa",
                                "latest_only": "true"})
    assert latest.status_code == 200, latest.text
    events = latest.json()["events"]
    assert [e["seq"] for e in events] == [new], events
    assert events[0]["effective"] is True

    default = client.get("/api/a2a/status", headers=_headers,
                         params={"repository": REPO, "issue": ISSUE, "agent": "qa"})
    assert default.status_code == 200, default.text
    assert [e["seq"] for e in default.json()["events"]] == [new, old], \
        default.json()["events"]

    full = client.get("/api/a2a/status", headers=_headers,
                      params={"repository": REPO, "issue": ISSUE, "agent": "qa",
                              "include_superseded": "true"})
    assert full.status_code == 200, full.text
    by_seq = {e["seq"]: e for e in full.json()["events"]}
    assert by_seq[old]["effective"] is False, by_seq
    assert by_seq[old]["superseded_by_seq"] == new
    assert by_seq[new]["effective"] is True


def test_supersede_terminal_409_and_repeat_idempotent(client):
    seq = _running("qa", source_seq=120)
    body = {"repository": REPO, "issue_number": ISSUE, "agent": "qa",
            "seq": seq, "reason": "manual supersede"}
    first = client.post("/api/a2a/supersede", headers=_headers, json=body)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "superseded"
    assert first.json()["already"] is False

    again = client.post("/api/a2a/supersede", headers=_headers, json=body)
    assert again.status_code == 200, again.text
    assert again.json()["already"] is True

    done = _running("qa", status="completed")
    terminal = client.post("/api/a2a/supersede", headers=_headers,
                           json={**body, "seq": done})
    assert terminal.status_code == 409, terminal.text
    assert terminal.json()["reason_code"] == "event_terminal"


def test_supersede_rejects_cross_agent(client):
    seq = _running("qa", source_seq=120)
    resp = client.post("/api/a2a/supersede", headers=_headers, json={
        "repository": REPO, "issue_number": ISSUE, "agent": "coding",
        "seq": seq, "reason": "wrong agent"})
    assert resp.status_code == 409, resp.text
    assert resp.json()["reason_code"] == "event_agent_mismatch"


def test_supersede_rejects_cross_issue(client):
    seq = _running("qa", source_seq=120)
    resp = client.post("/api/a2a/supersede", headers=_headers, json={
        "repository": REPO, "issue_number": str(int(ISSUE) + 1), "agent": "qa",
        "seq": seq, "reason": "wrong issue"})
    assert resp.status_code == 409, resp.text
    assert resp.json()["reason_code"] == "event_issue_mismatch"


def test_supersede_dry_run_does_not_write(client):
    seq = _running("qa", source_seq=120)
    resp = client.post("/api/a2a/supersede", headers=_headers, json={
        "repository": REPO, "issue_number": ISSUE, "agent": "qa",
        "seq": seq, "reason": "plan only", "dry_run": True})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["dry_run"] is True
    assert data["target_status"] == "superseded"
    assert find_event_by_seq(REPO_KEY, seq)["status"] == "running"


def test_cancel_sets_terminal_and_clears_queue(client):
    running = _running("qa", source_seq=120)
    queued = _running("qa", source_seq=220, status="queued")
    resp = client.post("/api/a2a/cancel", headers=_headers, json={
        "repository": REPO, "issue_number": ISSUE, "agent": "qa",
        "seq": running, "reason": "user cancelled"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "cancelled"
    assert queued in data["cleared_queue_seqs"], data
    assert find_event_by_seq(REPO_KEY, running)["status"] == "cancelled"
    assert find_event_by_seq(REPO_KEY, queued)["status"] == "cancelled"

def _fake_dispatch(repo_key, seq, *args, **kwargs):
    return {"status": "ok", "seq": int(seq or 0)}


def _patch_dispatch(monkeypatch):
    import src.domains.runtime.a2a_dispatch as a2a_dispatch_mod
    import src.domains.runtime.routes.webhook as webhook_mod
    monkeypatch.setattr(a2a_dispatch_mod, "run_a2a_dispatch", _fake_dispatch)
    monkeypatch.setattr(webhook_mod, "run_a2a_dispatch", _fake_dispatch)


def _source_event(agent="issue"):
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title="source",
        issue_id=f"#{ISSUE}", source="a2a", agent_type=agent,
        summary="source", payload={"issue_number": ISSUE}, status="running")


def _handoff(client, source_seq, context, agent="qa"):
    return client.post("/api/a2a", headers=_headers, json={
        "agent": agent,
        "payload": {"repository": REPO, "account": "owner/repo",
                    "issue_number": ISSUE, "context": context,
                    "source_seq": int(source_seq)}})


def _seed_task(task_id, event_seq, agent_type="coding"):
    from src.kernel.auth_sdk import auth_token
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "prompt, status, issue_id, event_seq, started_at) "
            "VALUES (?, 'sess', 1, ?, ?, 'p', 'running', ?, ?, '2026-12-17T00:00:00+00:00')",
            (task_id, REPO_KEY, agent_type, f"#{ISSUE}", int(event_seq)))
        db.commit()
    return auth_token.issue_session_token(
        session_key=task_id, repo_key=REPO_KEY, agent_type=agent_type)


def _complete(client, token, next_hop="qa"):
    return client.post("/api/tasks/complete",
                       json={"result_text": "done", "next_hop": next_hop},
                       headers={"Authorization": f"Bearer {token}"})


def _status(client, include_superseded=False, latest_only=False):
    params = {"repository": REPO, "issue": ISSUE, "agent": "qa"}
    if include_superseded:
        params["include_superseded"] = "true"
    if latest_only:
        params["latest_only"] = "true"
    return client.get("/api/a2a/status", headers=_headers, params=params)


def test_handoff_then_next_hop_same_round_reuses(client, monkeypatch):
    _patch_dispatch(monkeypatch)
    source_seq = _source_event()
    hand = _handoff(client, source_seq, "round reuse")
    assert hand.status_code == 200, hand.text
    hand_seq = int(hand.json().get("seq") or 0)
    assert hand_seq > 0, hand.text

    token = _seed_task("t7178_reuse", source_seq)
    done = _complete(client, token)
    assert done.status_code == 200, done.text
    hop = done.json().get("next_hop") or {}
    assert hop.get("reused") is True, done.text
    assert hop.get("seq") == hand_seq, done.text
    assert hop.get("superseded_old") == [], done.text

    body = _status(client).json()
    assert [e["seq"] for e in body["events"]] == [hand_seq], body
    assert body["events"][0]["active"] is True, body


def test_next_hop_new_round_supersedes_handoff(client, monkeypatch):
    _patch_dispatch(monkeypatch)
    old_source = _source_event()
    new_source = _source_event()
    hand = _handoff(client, old_source, "old round")
    assert hand.status_code == 200, hand.text
    old_seq = int(hand.json().get("seq") or 0)

    token = _seed_task("t7178_newround", new_source)
    done = _complete(client, token)
    assert done.status_code == 200, done.text
    hop = done.json().get("next_hop") or {}
    new_seq = int(hop.get("seq") or 0)
    assert new_seq > 0 and new_seq != old_seq, done.text
    assert hop.get("reused") is False, done.text
    assert hop.get("superseded_old") == [old_seq], done.text

    assert find_event_by_seq(REPO_KEY, old_seq)["status"] == "superseded"
    assert _payload_of(old_seq)["superseded_by_seq"] == new_seq

    body = _status(client, latest_only=True).json()
    assert [e["seq"] for e in body["events"]] == [new_seq], body
    body_full = _status(client).json()
    assert sorted(e["seq"] for e in body_full["events"]) == sorted([old_seq, new_seq]), body_full
    full = _status(client, include_superseded=True).json()
    by_seq = {e["seq"]: e for e in full["events"]}
    assert by_seq[old_seq]["effective"] is False, full
    assert by_seq[old_seq]["superseded_by_seq"] == new_seq, full
    assert by_seq[new_seq]["effective"] is True, full


def test_next_hop_idempotent_conflict_reports_actual_superseded(client, monkeypatch):
    _patch_dispatch(monkeypatch)
    old = _running("qa", source_seq=120)
    settled = append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
        issue_id=f"#{ISSUE}", source="a2a", agent_type="qa",
        summary=f"A2A: → qa", status="completed",
        payload={"issue_number": ISSUE, "source_seq": 330},
        idempotency_key="auto:t7178_conflict:qa")
    assert settled > 0

    token = _seed_task("t7178_conflict", 330)
    done = _complete(client, token)
    assert done.status_code == 200, done.text
    hop = done.json().get("next_hop") or {}
    assert hop.get("reused") is True, done.text
    assert hop.get("seq") == settled, done.text
    assert hop.get("superseded_old") == [old], done.text
    assert find_event_by_seq(REPO_KEY, old)["status"] == "superseded"
    assert _payload_of(old)["superseded_by_seq"] == settled


def test_same_round_different_intent_is_not_reused():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()
    old = append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
        issue_id=f"#{ISSUE}", source="a2a", agent_type="qa",
        summary="A2A: → qa",
        payload={"issue_number": ISSUE, "source_seq": 120,
                 "context": "first requirement"}, status="running")

    updated = prepare_a2a_round_dedup(
        REPO_KEY, f"#{ISSUE}", "qa",
        {"source_seq": 120, "context": "updated requirement"})
    assert updated["reuse_seq"] == 0, updated
    assert updated["supersede_seqs"] == [old], updated

    same = prepare_a2a_round_dedup(
        REPO_KEY, f"#{ISSUE}", "qa",
        {"source_seq": 120, "context": "first requirement"})
    assert same["reuse_seq"] == old, same
    assert same["supersede_seqs"] == [], same


def test_handoff_same_round_same_context_reuses(client, monkeypatch):
    _patch_dispatch(monkeypatch)
    source_seq = _source_event()
    first = _handoff(client, source_seq, "same requirement")
    assert first.status_code == 200, first.text
    first_seq = int(first.json().get("seq") or 0)
    assert first_seq > 0, first.text

    second = _handoff(client, source_seq, "same requirement")
    assert second.status_code == 200, second.text
    data = second.json()
    assert data.get("reused") is True, data
    assert data.get("seq") == first_seq, data
    assert data.get("superseded_old") == [], data
    assert [e["seq"] for e in _status(client).json()["events"]] == [first_seq]


def test_handoff_new_round_supersedes_active_with_superseded_old(client, monkeypatch):
    _patch_dispatch(monkeypatch)
    old_source = _source_event()
    new_source = _source_event()
    first = _handoff(client, old_source, "same requirement")
    assert first.status_code == 200, first.text
    old_seq = int(first.json().get("seq") or 0)

    second = _handoff(client, new_source, "same requirement")
    assert second.status_code == 200, second.text
    data = second.json()
    new_seq = int(data.get("seq") or 0)
    assert new_seq > 0 and new_seq != old_seq, data
    assert data.get("reused") is False, data
    assert data.get("superseded_old") == [old_seq], data
    assert find_event_by_seq(REPO_KEY, old_seq)["status"] == "superseded"
    assert _payload_of(old_seq)["superseded_by_seq"] == new_seq
    assert [e["seq"] for e in _status(client).json()["events"]] == [new_seq]


def test_handoff_same_round_updated_context_supersedes(client, monkeypatch):
    _patch_dispatch(monkeypatch)
    source_seq = _source_event()
    first = _handoff(client, source_seq, "first requirement")
    assert first.status_code == 200, first.text
    old_seq = int(first.json().get("seq") or 0)

    second = _handoff(client, source_seq, "updated requirement")
    assert second.status_code == 200, second.text
    data = second.json()
    new_seq = int(data.get("seq") or 0)
    assert new_seq > 0 and new_seq != old_seq, data
    assert data.get("reused") is False, data
    assert data.get("superseded_old") == [old_seq], data
    assert find_event_by_seq(REPO_KEY, old_seq)["status"] == "superseded"


def test_explicit_handoff_over_auto_event_same_round_supersedes(client):
    auto = append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
        issue_id=f"#{ISSUE}", source="a2a", agent_type="qa",
        summary="A2A: → qa",
        payload={"issue_number": ISSUE, "source_seq": 120,
                 "auto_advance": True, "context": "auto synthesized"},
        status="running")
    plan = prepare_a2a_round_dedup(
        REPO_KEY, f"#{ISSUE}", "qa",
        {"source_seq": 120, "context": "explicit new requirement"})
    assert plan["reuse_seq"] == 0, plan
    assert plan["supersede_seqs"] == [auto], plan

    paired = prepare_a2a_round_dedup(
        REPO_KEY, f"#{ISSUE}", "qa",
        {"source_seq": 120, "auto_advance": True,
         "context": "auto synthesized"})
    assert paired["reuse_seq"] == auto, paired


def test_supersede_timeout_terminal_409(client):
    seq = _running("qa", source_seq=120, status="timeout")
    resp = client.post("/api/a2a/supersede", headers=_headers, json={
        "repository": REPO, "issue_number": ISSUE, "agent": "qa",
        "seq": seq, "reason": "timeout must be terminal"})
    assert resp.status_code == 409, resp.text
    assert resp.json()["reason_code"] == "event_terminal", resp.text
    assert find_event_by_seq(REPO_KEY, seq)["status"] == "timeout"


def test_next_hop_dispatch_failed_reports_superseded_old(client, monkeypatch):
    import src.domains.runtime.a2a_dispatch as dispatch_mod
    old = _running("qa", source_seq=111)
    new_source = _source_event()
    token = _seed_task("t7178_dispatch_fail", new_source)

    def _fail_dispatch(repo_key, seq, *args, **kwargs):
        return {"status": "failed", "seq": int(seq or 0), "error": "boom"}

    monkeypatch.setattr(dispatch_mod, "run_a2a_dispatch", _fail_dispatch)
    done = _complete(client, token)
    assert done.status_code == 200, done.text
    hop = done.json().get("next_hop") or {}
    assert hop.get("ok") is False, done.text
    assert hop.get("reason") == "dispatch_failed", done.text
    assert hop.get("superseded_old") == [old], done.text
    assert find_event_by_seq(REPO_KEY, old)["status"] == "superseded"
