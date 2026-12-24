"""Issue #6831: task enumeration caliber closes end-to-end.

Proves three defects through the API seam:
1. `runtime_tasks_list` returns `total`/`has_more` and honours `offset`, so paging
   by `offset += limit` enumerates exactly `total` rows (no silent truncation).
2. `runtime_machine_health_detail` states its counting window/status set/excluded
   category and returns `last_failure_task_id` for `last_failure_at`, so the health
   count can be traced to an enumerable task row.
3. The same seq yields identical `runtime_id`/`engine_type` in `events_list` and
   `events_detail` when attribution only comes from the event-side engine name.
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock

OWNER, REPO = "issue6831", "caliber"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue6831_t"

client = TestClient(app)
_uid = None
_headers = {}
_admin = {"id": "admin-6831", "username": "admin6831", "token_type": "admin"}


def _jwt_access_token(user_id, username):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version FROM grape_accounts WHERE id=?", (user_id,))
        row = c.fetchone()
    return create_access_token(user_id, username, row[0] if row else 0)


def setup_module():
    global _uid
    from src.domains.mgmt.auth.grape_account_db import create_grape_account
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
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join, is_admin) "
            "VALUES (?,?,1,1)", (_uid["id"], REPO_KEY))
        db.commit()


def teardown_module():
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
        if _uid:
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (_uid["id"],))
        db.commit()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM agent_runtimes WHERE provider='issue6831'")
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _runtime(name):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, "
            "provider, installed, healthy) VALUES (?,?,0,'online','issue6831',1,1)",
            (name, name))
        rid = c.lastrowid
        db.commit()
    return rid


def _task(task_id, runtime_id, status="completed", exit_code=0, failure_category="",
          completed_at=None, created_at=None, event_seq=0, agent_type="coding"):
    now = datetime.now(timezone.utc)
    completed_at = completed_at or now.isoformat()
    created_at = created_at or now.isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "agent_type, prompt, status, exit_code, failure_category, created_at, completed_at) "
            "VALUES (?,?,?,?,?,?,'p',?,?,?,?,?)",
            (task_id, f"sess-{task_id}", runtime_id, event_seq, REPO_KEY, agent_type,
             status, exit_code, failure_category, created_at, completed_at))
        db.commit()
    return task_id


def _event(seq, runtime_name, agent_type="coding"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, title, summary, "
            "status, runtime, payload) VALUES (?,?,'a2a_event',?,?,?,'completed',?,'{}')",
            (seq, REPO_KEY, agent_type, f"evt-{seq}", "s", runtime_name))
        db.commit()
    return seq


@pytest.fixture(autouse=True)
def _fresh():
    _clean()
    yield
    _clean()


@pytest.fixture
def admin_client():
    from src.api.deps import require_runtime_read
    app.dependency_overrides[require_runtime_read] = lambda: dict(_admin)
    yield TestClient(app)
    app.dependency_overrides.pop(require_runtime_read, None)


class TestTasksListEnumeration:
    def test_offset_paging_union_equals_total(self, admin_client):
        rid = _runtime("issue6831-page-rt")
        base = datetime.now(timezone.utc)
        ids = []
        for i in range(5):
            tid = f"i6831-page-{i}"
            _task(tid, rid, created_at=(base - timedelta(minutes=i)).isoformat(),
                  completed_at=(base - timedelta(minutes=i)).isoformat())
            ids.append(tid)

        first = admin_client.get(
            f"/api/runtime/runtimes/{rid}/tasks", params={"limit": 2, "offset": 0}).json()
        assert first["total"] == 5
        assert first["has_more"] is True
        assert first["limit"] == 2 and first["offset"] == 0

        collected = []
        offset = 0
        while True:
            page = admin_client.get(
                f"/api/runtime/runtimes/{rid}/tasks",
                params={"limit": 2, "offset": offset}).json()
            collected.extend(t["id"] for t in page["tasks"])
            if not page["has_more"]:
                break
            offset += 2

        assert sorted(collected) == sorted(ids)
        assert len(collected) == first["total"]
        last = admin_client.get(
            f"/api/runtime/runtimes/{rid}/tasks", params={"limit": 2, "offset": 4}).json()
        assert last["has_more"] is False
        assert len(last["tasks"]) == 1


class TestMachineHealthCaliber:
    def test_detail_states_caliber_and_last_failure_task_id(self, admin_client):
        rid = _runtime("issue6831-health-rt")
        now = datetime.now(timezone.utc)
        _task("i6831-health-ok", rid, status="completed", exit_code=0,
              completed_at=(now - timedelta(minutes=5)).isoformat())
        _task("i6831-health-fail", rid, status="failed", exit_code=1,
              completed_at=(now - timedelta(minutes=2)).isoformat())

        d = admin_client.get(f"/api/runtime/admin/machine-health/{rid}").json()
        assert d["stats_window_days"] >= 1
        assert d["stats_window_start"]
        assert set(d["counted_statuses"]) == {"completed", "failed", "cancelled", "timeout_failed"}
        assert d["excluded_failure_categories"] == ["sandbox_resource"]
        assert d["last_failure_task_id"] == "i6831-health-fail"
        assert d["last_failure_at"]

    def test_platform_rejection_is_excluded_from_chain(self, admin_client):
        rid = _runtime("issue6831-health-plat-rt")
        now = datetime.now(timezone.utc)
        _task("i6831-health-self", rid, status="failed", exit_code=1,
              completed_at=(now - timedelta(minutes=3)).isoformat())
        _task("i6831-health-plat", rid, status="failed", exit_code=-1,
              failure_category="sandbox_resource",
              completed_at=(now - timedelta(minutes=1)).isoformat())

        d = admin_client.get(f"/api/runtime/admin/machine-health/{rid}").json()
        # 平台拒绝行透明跳过连败链，last_failure 指向真实自因失败任务。
        assert d["last_failure_task_id"] == "i6831-health-self"
        assert d["failed_platform_tasks"] >= 1


class TestEventsAttributionConsistency:
    def test_sequenced_event_matches_between_list_and_detail(self):
        rid = _runtime("issue6831eng")
        seq = _event(6831001, "issue6831eng-cred0")
        # runtime_id=0：归属只能由 events.runtime 实例名解析，list 旧实现会漏成 null。
        _task("i6831-seq-task", 0, status="completed", event_seq=seq)

        detail = client.get(f"/api/events/detail/{seq}", headers=_headers).json()
        listed = client.get(f"/api/events/{OWNER}/{REPO}", headers=_headers).json()
        row = next(e for e in listed["events"] if e["seq"] == seq)

        assert detail["runtime_id"] == rid
        assert detail["engine_type"] == "issue6831eng"
        assert row["runtime_id"] == detail["runtime_id"]
        assert row["engine_type"] == detail["engine_type"]