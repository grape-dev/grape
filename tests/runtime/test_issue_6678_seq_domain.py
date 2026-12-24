"""Issue #6678：任务视图 event_seq 域标注 + events detail 404 分域。

Seam（公开接口）：
- `GET /api/runtime/tasks/{task_id}/detail`（runtime_task_detail）
- `GET /api/tasks/current`（tasks_current）
- `GET /api/events/detail/{seq}`（events_detail）

autopilot 任务的 event_seq 落在 9e8 合成域，与 events 表 live seq 属两套命名空间。
任务视图须回传 seq_domain，events detail 的「无行」分支须可区分「真缺失」与「另一域」，
且 live seq 行为不回退。
"""
import os
import sys
import uuid

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.auth_sdk import auth_token
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

_REPO = "gitcode:6678/demo"
_TASK_PREFIX = "t6678-"
_AUTOPILOT_SEQ = 900045104
_LIVE_SEQ = 12345
_LIVE_MISSING_SEQ = 800000000


@pytest.fixture(autouse=True)
def _clean():
    def _run():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", (_TASK_PREFIX + "%",))
            c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
            db.commit()
    _run()
    yield
    _run()


@pytest.fixture
def api_user():
    from src.api.deps import (require_no_session_token, require_no_session_token_or_admin,
                              require_runtime_read)
    user = {"id": "u6678", "username": "tester"}
    app.dependency_overrides[require_no_session_token] = lambda: user
    app.dependency_overrides[require_no_session_token_or_admin] = lambda: user
    app.dependency_overrides[require_runtime_read] = lambda: user
    yield user
    for dep in (require_no_session_token, require_no_session_token_or_admin,
                require_runtime_read):
        app.dependency_overrides.pop(dep, None)


@pytest.fixture
def events_user():
    from src.api.deps import get_current_user_or_api_key
    user = {"id": "u6678", "username": "tester"}
    app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    yield user
    app.dependency_overrides.pop(get_current_user_or_api_key, None)


def _insert_task(event_seq):
    task_id = f"{_TASK_PREFIX}{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, skill, prompt, status, user_id, account) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, f"s-{task_id}", 1, event_seq, "autopilot-test", _REPO, "coding",
             "coding-cli-1", "p", "running", "u6678", "tester"))
        db.commit()
    return task_id


def _insert_live_event():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, "
            "status, entity_type, payload) VALUES (?,?,?,?,?,?,?,?,?)",
            (_REPO, "#1", "issue_opened", "issue", "t", "s", "completed", "", "{}"))
        seq = c.lastrowid
        db.commit()
    return seq


class TestTaskViewsSeqDomain:
    """三个任务视图共用同一 seq 域投影：detail / current / runtime tasks list。"""

    def _by_view(self, view, task_id):
        if view == "detail":
            r = client.get(f"/api/runtime/tasks/{task_id}/detail")
            assert r.status_code == 200
            return r.json()
        if view == "current":
            tk = auth_token.issue_session_token(
                session_key=task_id, repo_key=_REPO, agent_type="coding", user_id=0)
            r = client.get("/api/tasks/current",
                           headers={"Authorization": f"Bearer {tk}"})
            assert r.status_code == 200
            return r.json()["task"]
        r = client.get("/api/runtime/runtimes/1/tasks")
        assert r.status_code == 200
        matched = [t for t in r.json()["tasks"] if t["id"] == task_id]
        assert matched, f"task {task_id} missing from runtime tasks list"
        return matched[0]

    @pytest.mark.parametrize("view", ["detail", "current", "runtime_tasks"])
    def test_autopilot_seq_tagged(self, api_user, view):
        task_id = _insert_task(_AUTOPILOT_SEQ)
        body = self._by_view(view, task_id)
        assert body["event_seq"] == _AUTOPILOT_SEQ
        assert body["seq_domain"] == "autopilot"
        assert body["no_seq_mapping"] is False

    @pytest.mark.parametrize("view", ["detail", "current", "runtime_tasks"])
    def test_live_seq_tagged(self, api_user, view):
        task_id = _insert_task(_LIVE_SEQ)
        body = self._by_view(view, task_id)
        assert body["seq_domain"] == "live"
        assert body["no_seq_mapping"] is False

    @pytest.mark.parametrize("view", ["detail", "current", "runtime_tasks"])
    def test_zero_seq_marks_no_mapping(self, api_user, view):
        task_id = _insert_task(0)
        body = self._by_view(view, task_id)
        assert body["seq_domain"] == "none"
        assert body["no_seq_mapping"] is True


class TestEventsDetailSeqDomain:
    def test_autopilot_seq_reports_not_live(self, events_user):
        r = client.get(f"/api/events/detail/{_AUTOPILOT_SEQ}")
        assert r.status_code == 404
        detail = r.json()["detail"]
        assert detail["message"] == "事件未找到"
        assert detail["seq_domain"] == "autopilot"
        assert detail["seq_domain_not_live"] is True
        assert detail["seq_domain_not_live_reasons"] == [
            "autopilot_seq_not_in_live_domain"]

    def test_live_missing_seq_not_mismatch(self, events_user):
        r = client.get(f"/api/events/detail/{_LIVE_MISSING_SEQ}")
        assert r.status_code == 404
        detail = r.json()["detail"]
        assert detail["seq_domain"] == "live"
        assert detail["seq_domain_not_live"] is False
        assert detail["seq_domain_not_live_reasons"] == []

    def test_live_existing_seq_unchanged(self, events_user, monkeypatch):
        monkeypatch.setattr("src.api.deps.check_repo_access", lambda user, repo: None)
        seq = _insert_live_event()
        r = client.get(f"/api/events/detail/{seq}")
        assert r.status_code == 200
        assert r.json()["seq_scope"] == "live"