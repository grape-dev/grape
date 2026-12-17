"""Issue #6563：a2a_event 的「移交来源 → 交办目标」契约与口径一致性。

验收：
- 写入侧为 a2a_event 补写 source_agent / target_agent，来源可由 source_seq
  指向的源事件 agent_type 推导；
- ``/api/a2a/status`` 与 events list/detail 对同一 seq 输出同一组
  source_agent / target_agent，status 补齐 summary；
- a2a_event 标题不再承载「Cross-pipeline handoff → …」链路文案。
"""
from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_6563_a2a_identity.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

import pytest  # noqa: E402

from src.api.db_setup import init_database  # noqa: E402
from src.domains.mgmt.auth.grape_account_db import create_grape_account  # noqa: E402
from src.domains.runtime.event_store import append_event, find_event_by_seq  # noqa: E402
from src.domains.runtime.pipeline.title_backfill import _is_placeholder_title  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

init_database()

REPO_KEY = "gitcode:owner/repo"
REPO = "owner/repo"
ISSUE = "7"
ISSUE_TITLE = "真实需求：统一 a2a_event 元数据口径"
USERNAME = "issue6563_t"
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
    global _uid, _headers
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
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (REPO_KEY, "owner", "repo", REPO))
        if _uid:
            c.execute(
                "INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join, is_admin) "
                "VALUES (?,?,1,1)", (_uid["id"], REPO_KEY))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title) "
            "VALUES (0,'',?,?,?)", (REPO_KEY, ISSUE, ISSUE_TITLE))
        db.commit()


@pytest.fixture()
def client():
    _clean()
    from fastapi.testclient import TestClient
    from src.api.main import app
    return TestClient(app)


def _source_event(agent="vod"):
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event",
        title=ISSUE_TITLE, issue_id=f"#{ISSUE}", source="a2a",
        agent_type=agent, summary=f"A2A: → {agent}",
        payload={"issue_number": ISSUE}, status="completed")


def _payload_of(seq: int) -> dict:
    row = find_event_by_seq(REPO_KEY, seq) or {}
    return json.loads(row.get("payload") or "{}")


def test_append_event_fills_identity_from_source_seq():
    src_seq = _source_event("vod")
    seq = append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title=ISSUE_TITLE,
        issue_id=f"#{ISSUE}", source="a2a", agent_type="issue",
        summary="A2A: → issue", payload={"issue_number": ISSUE, "source_seq": src_seq},
        status="running")
    payload = _payload_of(seq)
    assert payload["source_agent"] == "vod", payload
    assert payload["target_agent"] == "issue", payload


def test_cross_scene_handoff_write_fills_identity():
    src_seq = _source_event("vod")
    seq = append_event(
        repo_key=REPO_KEY, event_type="cross_scene_handoff",
        title="Cross-pipeline handoff → 可信执行/coding", issue_id=f"#{ISSUE}",
        source="a2a", agent_type="coding",
        payload={"issue_number": ISSUE, "source_seq": src_seq}, status="completed")
    payload = _payload_of(seq)
    assert payload["source_agent"] == "vod", payload
    assert payload["target_agent"] == "coding", payload


def test_status_and_events_expose_consistent_identity(client):
    src_seq = _source_event("vod")
    r = client.post("/api/a2a", json={
        "agent": "issue",
        "source_event_seq": src_seq,
        "payload": {"repository": REPO, "account": REPO,
                    "issue_number": ISSUE, "context": "跨流水线接续"},
    })
    assert r.status_code == 200, r.text
    seq = r.json()["seq"]
    assert seq > 0

    status = client.get("/api/a2a/status", params={"repository": REPO, "issue": ISSUE})
    assert status.status_code == 200, status.text
    entry = next(e for e in status.json()["events"] if e["seq"] == seq)
    assert entry["agent"] == "issue"
    assert entry["summary"] == "A2A: → issue", entry
    assert entry["source_agent"] == "vod", entry
    assert entry["target_agent"] == "issue", entry

    detail = client.get(f"/api/events/detail/{seq}", headers=_headers)
    assert detail.status_code == 200, detail.text
    d = detail.json()
    assert d["source_agent"] == "vod", d
    assert d["target_agent"] == "issue", d

    listed = client.get(f"/api/events/{REPO}", params={"issue": ISSUE},
                        headers=_headers)
    assert listed.status_code == 200, listed.text
    row = next(e for e in listed.json()["events"] if e["seq"] == seq)
    assert (row["source_agent"], row["target_agent"]) == ("vod", "issue"), row


def test_legacy_link_title_treated_as_placeholder():
    assert _is_placeholder_title("Cross-pipeline handoff → 可信执行/vod")
    assert _is_placeholder_title("Cross-pipeline A2A → vod")
    assert not _is_placeholder_title(ISSUE_TITLE)


def test_read_identity_falls_back_to_agent_type():
    from src.domains.runtime.a2a_event_identity import read_a2a_identity
    assert read_a2a_identity({"target_scene_id": "x"}, "qa") == ("", "qa")
    assert read_a2a_identity({"source_agent": "vod", "target_agent": "issue"},
                             "issue") == ("vod", "issue")