"""Issue #6856：任务状态读失败时，issues detail.events[] 的溯源字段仍与 events detail 同源。

`status_source`/`status_updated_at` 只依赖 events 行，`agent_tasks` 读失败不应让这两个
字段在 issues detail 侧整体消失——否则同 seq 两接口一边有标注、一边没有，消费方仍会
把缺失当成「无来源」而回退到别处自行推断。`latest_event` 与 `events[]` 同一条也必须
带齐标注。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.kernel.time_utils import normalize_event_time
from src.domains.mgmt.auth.grape_account_db import create_grape_account

OWNER, REPO = "issue6856", "statusannot"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue6856_t"
NUM = "6856"

client = TestClient(app)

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
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join, is_admin) VALUES (?,?,1,1)",
            (_uid["id"], REPO_KEY))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
        for table in ("issue", "issue_state"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        if _uid:
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (_uid["id"],))
        db.commit()


def _reset():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        for table in ("issue", "issue_state"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _reset()
    yield
    _reset()


def _insert_event(issue_id, status):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status, "
            "entity_type, payload, created_at, started_at, completed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (REPO_KEY, issue_id, "a2a_event", "coding", "coding-evt", "s", status, "", "{}",
             "2026-12-15 01:00:00", "2026-12-15 01:00:01",
             "2026-12-15 01:10:00" if status != "running" else ""))
        seq = c.lastrowid
        db.commit()
    return seq


DETAIL_URL = f"/api/issues/{OWNER}/{REPO}/{NUM}"
EVENT_DETAIL_URL = "/api/events/detail/{seq}"


def test_task_read_failure_keeps_event_annotations_consistent(monkeypatch):
    seq = _insert_event(f"#{NUM}", "completed")

    def _boom(*_a, **_k):
        raise RuntimeError("agent_tasks unavailable")

    monkeypatch.setattr("src.domains.runtime.event_status.latest_task_status_map", _boom)

    r = client.get(DETAIL_URL, headers=_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    ev = next(e for e in body["events"] if e["seq"] == seq)
    latest = body["latest_event"]
    det = client.get(EVENT_DETAIL_URL.format(seq=seq), headers=_headers).json()

    for item in (ev, latest):
        assert item["status"] == "completed"
        assert item["status_source"] == "events.status"
        assert item["status_updated_at"] == normalize_event_time("2026-12-15 01:10:00")
        assert item["task_status"] is None
        assert item["status_conflict"] is False

    assert (ev["status_source"], ev["status_updated_at"]) == (
        det["status_source"], det["status_updated_at"])
