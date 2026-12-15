"""Issue #6621：issues detail.events[] 与 events detail 同 seq 状态口径一致。

Seam（公开接口）：
- `GET /api/issues/{owner}/{repo}/{number}`（issues_detail）：`events[]` 条目
- `GET /api/events/detail/{seq}`（events_detail）：同一 seq 的权威读链

两个写回时序都覆盖：
- 事件行先落终态、任务行仍是 running（任务写回滞后）；
- 任务行先落终态、事件行仍是 running（事件写回滞后）。

两种时序下 events[] 的 status 一律取请求时 events 行值，task_status 只作对照；
任务行与事件行不一致时 `status_conflict=true`，不得覆盖 events 行状态。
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

OWNER, REPO = "issue6621", "statusconsistency"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue6621_t"
NUM = "6621"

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
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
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
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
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


def _insert_event(issue_id, status, event_type="a2a_event", agent="coding"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status, "
            "entity_type, payload) VALUES (?,?,?,?,?,?,?,?,?)",
            (REPO_KEY, issue_id, event_type, agent, f"{agent}-evt", "s", status, "", "{}"))
        seq = c.lastrowid
        db.commit()
    return seq


def _set_event_times(seq, *, created_at, started_at="", completed_at=""):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET created_at=?, started_at=?, completed_at=? WHERE seq=?",
                  (created_at, started_at, completed_at, seq))
        db.commit()


def _insert_task(seq, status, *, created_at, started_at="", completed_at="", task_id=None):
    task_id = task_id or f"t_6621_{seq}_{status}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "agent_type, status, prompt, created_at, started_at, completed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, "sess-6621", 0, seq, REPO_KEY, "coding", status, "",
             created_at, started_at or None, completed_at or None))
        db.commit()
    return task_id


DETAIL_URL = f"/api/issues/{OWNER}/{REPO}/{NUM}"
EVENT_DETAIL_URL = "/api/events/detail/{seq}"


def _issue_event(seq):
    r = client.get(DETAIL_URL, headers=_headers)
    assert r.status_code == 200, r.text
    for ev in r.json()["events"]:
        if ev["seq"] == seq:
            return ev
    raise AssertionError(f"seq {seq} not found in issues detail events")


def _event_detail(seq):
    r = client.get(EVENT_DETAIL_URL.format(seq=seq), headers=_headers)
    assert r.status_code == 200, r.text
    return r.json()


class TestWriteBackOrderConsistency:
    """两种写回时序下，同 seq 两端口 status/task_status 恒等，冲突以 events 为准。"""

    def test_event_terminal_first_task_still_running(self):
        # 事件行已终态，任务行尚未写回终态（仍是 running）
        seq = _insert_event(f"#{NUM}", "completed")
        _set_event_times(seq, created_at="2026-12-11 01:00:00",
                         started_at="2026-12-11 01:00:01",
                         completed_at="2026-12-11 01:10:00")
        _insert_task(seq, "running", created_at="2026-12-11 01:00:02",
                     started_at="2026-12-11 01:00:03")

        ev = _issue_event(seq)
        det = _event_detail(seq)

        assert ev["status"] == "completed"
        assert det["status"] == "completed"
        assert ev["task_status"] == "running"
        assert det["task_status"] == "running"
        assert ev["status_source"] == "events.status"
        assert det["status_source"] == "events.status"
        assert ev["status_conflict"] is True
        assert det["status_conflict"] is True
        assert ev["status_updated_at"] == normalize_event_time("2026-12-11 01:10:00")
        assert det["status_updated_at"] == ev["status_updated_at"]
        # issues detail.events[] 与 events detail 同 seq 恒等
        assert (ev["status"], ev["task_status"]) == (det["status"], det["task_status"])

    def test_task_terminal_first_event_still_running(self):
        # 任务行已终态，事件行尚未写回终态（仍是 running）
        seq = _insert_event(f"#{NUM}", "running")
        _set_event_times(seq, created_at="2026-12-11 02:00:00",
                         started_at="2026-12-11 02:00:01")
        _insert_task(seq, "completed", created_at="2026-12-11 02:00:02",
                     started_at="2026-12-11 02:00:03",
                     completed_at="2026-12-11 02:09:00")

        ev = _issue_event(seq)
        det = _event_detail(seq)

        # events 行权威：事件仍 running，任务行的 completed 只通过 status_conflict 暴露
        assert ev["status"] == "running"
        assert det["status"] == "running"
        assert ev["task_status"] == "completed"
        assert det["task_status"] == "completed"
        assert ev["status_source"] == "events.status"
        assert ev["status_conflict"] is True
        assert det["status_conflict"] is True
        assert ev["status_updated_at"] == normalize_event_time("2026-12-11 02:00:01")
        assert det["status_updated_at"] == ev["status_updated_at"]
        assert (ev["status"], ev["task_status"]) == (det["status"], det["task_status"])


class TestStatusAgreement:
    """两行一致时不误报冲突，且 completed/failed/cancelled/running 各态两端同值。"""

    @pytest.mark.parametrize("status", ["completed", "failed", "cancelled", "running"])
    def test_same_status_no_conflict(self, status):
        seq = _insert_event(f"#{NUM}", status)
        _set_event_times(seq, created_at="2026-12-11 03:00:00",
                         started_at="2026-12-11 03:00:01",
                         completed_at="2026-12-11 03:05:00" if status != "running" else "")
        _insert_task(seq, status, created_at="2026-12-11 03:00:02",
                     started_at="2026-12-11 03:00:03",
                     completed_at="2026-12-11 03:05:00" if status != "running" else "")

        ev = _issue_event(seq)
        det = _event_detail(seq)

        assert ev["status"] == status
        assert det["status"] == status
        assert ev["task_status"] == status
        assert det["task_status"] == status
        assert ev["status_conflict"] is False
        assert det["status_conflict"] is False
        assert ev["status_source"] == "events.status"
        assert ev["status_updated_at"] == det["status_updated_at"]


class TestNoTaskRow:
    """无任务行时 task_status 为 null（不是空串），且不伪造状态来源。"""

    def test_missing_task_row_yields_null_task_status(self):
        seq = _insert_event(f"#{NUM}", "completed")
        _set_event_times(seq, created_at="2026-12-11 04:00:00",
                         completed_at="2026-12-11 04:10:00")

        ev = _issue_event(seq)
        det = _event_detail(seq)

        assert ev["task_status"] is None
        assert det["task_status"] is None
        assert ev["status"] == "completed"
        assert det["status"] == "completed"
        assert ev["status_conflict"] is False
        assert ev["status_source"] == "events.status"
        assert ev["status_updated_at"] == normalize_event_time("2026-12-11 04:10:00")