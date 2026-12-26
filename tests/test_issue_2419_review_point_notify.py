import os
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.session_manager import db, db_lock, get_messages
from src.kernel.session_manager import db as user_db
from src.domains.mgmt.auth import grape_account_db
from src.domains.runtime import issues_center as ic

REPO = "gitcode:org/issue2419"
_uid = None


def setup_module():
    from src.api.db_setup import init_database
    init_database()
    global _uid
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='review_point_user'")
        c.execute("DELETE FROM unified_user_mapping WHERE gitcode_user='rp_eric'")
        db.commit()
    _uid = grape_account_db.create_grape_account("review_point_user", email=None, password="pw123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("review_point_user")
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM unified_user_mapping WHERE gitcode_user='rp_eric'")
        c.execute("INSERT INTO unified_user_mapping (user_id, gitcode_user, feishu_open_id, feishu_name, updated_at) "
                  "VALUES (0,?,?,?,datetime('now'))", ("rp_eric", "ou_rp_2419", "Eric"))
        c.execute("INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, webhook_id, bot_gitcode_token) "
                  "VALUES (?,?,?,?,1,'bot_2419_token')", (REPO, "org", "issue2419", "org/issue2419"))
        db.commit()
    try:
        user_db.mark_user_repo_join(_uid["id"], REPO, True, True)
    except Exception:
        pass


def teardown_module():
    if _uid:
        grape_account_db.soft_delete_account(_uid["id"])
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='review_point_user'")
        c.execute("DELETE FROM unified_user_mapping WHERE gitcode_user='rp_eric'")
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        db.commit()


def _seed_issue(issue_number, status="processing", stage=None):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, issue_number))
        c.execute("DELETE FROM chat_conversations WHERE repo_key=? AND issue_number=?", (REPO, issue_number))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, stage) "
            "VALUES (?,?,?,?,?,?,?)",
            (_uid["id"], "rp_eric", REPO, issue_number, "审核点通知需求", status, stage or ""))
        _cid = c.lastrowid
        db.commit()
        return _cid


def _issue_status(issue_number):
    with db_lock:
        return db.cursor().execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
            (REPO, issue_number)).fetchone()


def _conv_msg_count(issue_number, marker):
    with db_lock:
        row = db.cursor().execute(
            "SELECT conversation_id FROM issue WHERE repo_key=? AND issue_number=?",
            (REPO, issue_number)).fetchone()
    if not row or not row[0]:
        return 0, ""
    msgs = get_messages(row[0], limit=50)
    return len([m for m in msgs if marker in (m.get("content") or "")]), row[0]


def _seed_events(issue_number, statuses: dict):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id=?", (REPO, f"#{issue_number}"))
        for _ag, _st in statuses.items():
            c.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status) VALUES (?,?,?,?,?)",
                (REPO, f"#{issue_number}", "a2a_event", _ag, _st))
        db.commit()


_ALL_COMPLETED = {"vod": "completed", "issue": "completed", "coding": "completed",
                  "qa": "completed", "sre": "completed"}


class TestCloseIssueTasksNotify:

    def test_issue_closed_no_running_notifies(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        _seed_issue(67, status="processing", stage=None)
        n = ic.close_issue_tasks(REPO, 67)
        assert _issue_status(67)[0] == "pending_review"
        assert n == 1
        count, conv_id = _conv_msg_count(67, "🔎 需要你审核确认")
        assert count == 1, "Issue 关闭兜底转待审核应写入审核通知"
        body = next((m.get("content") or "" for m in get_messages(conv_id, limit=50)
                     if "🔎 需要你审核确认" in (m.get("content") or "")), "")
        assert "Issue 已关闭" in body, "审核点文案应说明关闭来源"
        counts = ic.get_im_notify_counters()
        assert counts.get("attempted") == 1
        assert counts.get("skipped_no_ctx") == 1

    def test_issue_closed_stage_pending_review_active_promotes(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        _seed_issue(68, status="active", stage="pending_review")
        ic.close_issue_tasks(REPO, 68)
        assert _issue_status(68)[0] == "pending_review"
        count, _ = _conv_msg_count(68, "🔎 需要你审核确认")
        assert count == 1

    def test_issue_closed_stage_done_completes_no_notify(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        _seed_issue(69, status="processing", stage="done")
        ic.close_issue_tasks(REPO, 69)
        assert _issue_status(69)[0] == "completed"
        count, _ = _conv_msg_count(69, "🔎 需要你审核确认")
        assert count == 0

    def test_issue_closed_repeat_no_duplicate(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        _seed_issue(70, status="pending_review", stage=None)
        ic.close_issue_tasks(REPO, 70)
        count, _ = _conv_msg_count(70, "🔎 需要你审核确认")
        assert count == 0
        assert ic.get_im_notify_counters().get("attempted", 0) == 0


class TestAutoFinalizeFallbackNotify:

    def test_failed_node_fallback_notifies(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        _seed_issue(65, status="processing", stage="sre")
        _seed_events(65, {**_ALL_COMPLETED, "qa": "failed"})
        out = ic.auto_finalize_issue_on_last_node(REPO, "#65", "sre", source="test")
        assert out == "pending_review_fallback", out
        assert _issue_status(65)[0] == "pending_review"
        count, conv_id = _conv_msg_count(65, "🔎 需要你审核确认")
        assert count == 1, "failed-node 回退待审核应写入审核通知"
        body = next((m.get("content") or "" for m in get_messages(conv_id, limit=50)
                     if "🔎 需要你审核确认" in (m.get("content") or "")), "")
        assert "qa" in body, "审核点文案应指明失败节点，供用户拍板后续处理"
        counts = ic.get_im_notify_counters()
        assert counts.get("attempted") == 1
        assert counts.get("skipped_no_ctx") == 1

    def test_auto_done_no_review_point_notify(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        _seed_issue(66, status="processing", stage="sre")
        _seed_events(66, _ALL_COMPLETED)
        with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
            _cli.return_value.get_issue_state.return_value = "open"
            _cli.return_value.close_issue.return_value = {"ok": True}
            _cli.return_value.list_prs.return_value = []
            out = ic.auto_finalize_issue_on_last_node(REPO, "#66", "sre", source="test")
        assert out == "auto_done", out
        count, _ = _conv_msg_count(66, "🔎 需要你审核确认")
        assert count == 0, "auto_done 非 pending_review，不应触发待审核通知"


class TestBotTakeoverNotify:

    def test_takeover_no_running_notifies(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        _seed_issue(71, status="processing", stage=None)
        n = ic._close_issue_tasks_bot_takeover(REPO, 71)
        assert _issue_status(71)[0] == "pending_review"
        assert n == 1
        count, conv_id = _conv_msg_count(71, "🔎 需要你审核确认")
        assert count == 1, "bot 接管转待审核应写入审核通知"
        body = next((m.get("content") or "" for m in get_messages(conv_id, limit=50)
                     if "🔎 需要你审核确认" in (m.get("content") or "")), "")
        assert "接管" in body, "审核点文案应说明接管来源"
        assert ic.get_im_notify_counters().get("attempted") == 1

    def test_takeover_stage_done_early_return_no_notify(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        _seed_issue(72, status="completed", stage="done")
        n = ic._close_issue_tasks_bot_takeover(REPO, 72)
        assert n == 0
        count, _ = _conv_msg_count(72, "🔎 需要你审核确认")
        assert count == 0
        assert ic.get_im_notify_counters().get("attempted", 0) == 0

    def test_takeover_repeat_no_duplicate(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        _seed_issue(73, status="pending_review", stage=None)
        ic._close_issue_tasks_bot_takeover(REPO, 73)
        count, _ = _conv_msg_count(73, "🔎 需要你审核确认")
        assert count == 0
        assert ic.get_im_notify_counters().get("attempted", 0) == 0


class TestPutStatusRouteNotify:

    def _put(self, cid, status):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.deps import get_current_user_or_api_key
        app.dependency_overrides[get_current_user_or_api_key] = lambda: {
            "id": _uid["id"], "username": "review_point_user", "auth_type": "api_key"}
        try:
            client = TestClient(app)
            return client.put(f"/api/issues/{cid}/status", json={"status": status})
        finally:
            app.dependency_overrides.pop(get_current_user_or_api_key, None)

    def test_put_to_pending_review_notifies(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        cid = _seed_issue(74, status="processing")
        r = self._put(cid, "pending_review")
        assert r.status_code == 200 and r.json()["ok"] is True, r.text
        assert _issue_status(74)[0] == "pending_review"
        count, _ = _conv_msg_count(74, "🔎 需要你审核确认")
        assert count == 1, "PUT 迁移入待审核应触发审核通知"
        assert ic.get_im_notify_counters().get("attempted") == 1

    def test_put_to_awaiting_input_notifies(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        cid = _seed_issue(75, status="processing")
        r = self._put(cid, "awaiting_input")
        assert r.status_code == 200, r.text
        count, _ = _conv_msg_count(75, "❓ 需要你补充信息")
        assert count == 1, "PUT 迁移入待澄清应触发澄清通知"
        assert ic.get_im_notify_counters().get("attempted") == 1

    def test_put_same_status_no_notify(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        cid = _seed_issue(76, status="pending_review")
        r = self._put(cid, "pending_review")
        assert r.status_code == 200, r.text
        count, _ = _conv_msg_count(76, "🔎 需要你审核确认")
        assert count == 0
        assert ic.get_im_notify_counters().get("attempted", 0) == 0

    def test_put_to_cancelled_no_notify(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        cid = _seed_issue(77, status="processing")
        r = self._put(cid, "cancelled")
        assert r.status_code == 200, r.text
        assert _issue_status(77)[0] == "cancelled"
        assert ic.get_im_notify_counters().get("attempted", 0) == 0


class TestReviewRejectAwaitingNotify:

    def test_reject_to_awaiting_notifies(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        _seed_issue(61, status="pending_review")
        out = ic._review_reject(REPO, 61, target="awaiting_input", reason="部署/运维二选一待用户确认")
        assert out == "rejected_awaiting_input", out
        assert _issue_status(61)[0] == "awaiting_input"
        count, conv_id = _conv_msg_count(61, "❓ 需要你补充信息")
        assert count == 1, "打回转澄清应写入待澄清通知"
        body = next((m.get("content") or "" for m in get_messages(conv_id, limit=50)
                     if "❓ 需要你补充信息" in (m.get("content") or "")), "")
        assert "部署/运维二选一待用户确认" in body, "reject reason 应作为澄清问题透传"
        counts = ic.get_im_notify_counters()
        assert counts.get("attempted") == 1
        assert counts.get("skipped_no_ctx") == 1

    def test_reject_to_processing_no_notify(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        _seed_issue(62, status="pending_review")
        out = ic._review_reject(REPO, 62, target="processing", reason="继续修改")
        assert out == "rejected_processing", out
        count, _ = _conv_msg_count(62, "❓ 需要你补充信息")
        assert count == 0
        assert ic.get_im_notify_counters().get("attempted", 0) == 0

    def test_reject_repeat_no_duplicate(self):
        ic._IM_NOTIFY_COUNTERS.clear()
        _seed_issue(63, status="awaiting_input")
        out = ic._review_reject(REPO, 63, target="awaiting_input", reason="再打回")
        assert out.startswith("noop"), out
        count, _ = _conv_msg_count(63, "❓ 需要你补充信息")
        assert count == 0
        assert ic.get_im_notify_counters().get("attempted", 0) == 0
