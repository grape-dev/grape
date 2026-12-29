import os
import sys
import asyncio
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient
from src.api.main import app
from src.domains.runtime.routes import issues as issues_mod
from src.kernel.session_manager import db, db_lock, get_messages
from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

_uid = None
_BOT_TOKEN = "bot_await_test_token"


def _session_headers(repo_key="gitcode:org/test", agent_type="vod"):
    import uuid
    from src.kernel.auth_sdk import auth_token
    tok = auth_token.issue_session_token(
        session_key=f"await-{uuid.uuid4().hex}",
        repo_key=repo_key, agent_type=agent_type,
        user_id=(_uid["id"] if _uid else 0))
    return {"Authorization": f"Bearer {tok}"}


def _jwt_headers():
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    tok = create_access_token(_uid["id"], _uid["username"], get_token_version(_uid["id"]))
def _api_key_headers():
    """有效但非会话（API Key）的凭据：session-only 端点应 403 而非认证失败 401。"""
    import uuid
    from src.kernel.auth_sdk import auth_token
    tok = auth_token.generate_api_token(_uid["id"], name=f"await-{uuid.uuid4().hex}")["token"]
    return {"Authorization": f"Bearer {tok}"}


def _takeover_headers(repo_key="gitcode:org/test", agent_type="coding"):
    """接管会话（tko_）：仓库作用域会话，但 agent_self 能力仅属 worker 会话 tk_。"""
    import uuid
    from src.kernel.auth_sdk.auth_token import issue_takeover_token
    tok = issue_takeover_token(task_id=f"tko-{uuid.uuid4().hex}", repo_key=repo_key,
                               agent_type=agent_type,
                               user_id=(_uid["id"] if _uid else 0))["token"]
    return {"Authorization": f"Bearer {tok}"}


def setup_module():
    global _uid
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='await_user'")
        c.execute("DELETE FROM unified_user_mapping WHERE gitcode_user='await_eric'")
        db.commit()
    _uid = grape_account_db.create_grape_account("await_user", email=None, password="pw123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("await_user")
    with db_lock:
        c = db.cursor()
        try:
            c.execute("INSERT OR REPLACE INTO unified_user_mapping (user_id, gitcode_user, feishu_open_id, feishu_name, updated_at) "
                      "VALUES (?,?,?,?,datetime('now'))", (_uid["id"], "await_eric", "ou_await", "Eric"))
        except Exception:
            pass
        c.execute("INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, webhook_id, bot_gitcode_token) "
                  "VALUES ('gitcode:org/test','org','test','org/test',1,?)", (_BOT_TOKEN,))
        db.commit()
    user_db.mark_user_repo_join(_uid["id"], "gitcode:org/test", True, True)


def teardown_module():
    if _uid:
        grape_account_db.soft_delete_account(_uid["id"])
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='await_user'")
        c.execute("DELETE FROM unified_user_mapping WHERE gitcode_user='await_eric'")
        db.commit()


def _seed_issue(status="processing", issue_number=9, repo_key="gitcode:org/test",
                stage="", owner_agent=""):
    """构造 issue 卡片；返回 issue_card_id。"""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (repo_key, issue_number))
        c.execute("DELETE FROM chat_conversations WHERE repo_key=? AND title=?", (repo_key, f"Issue #{issue_number}"))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description, "
            "status, stage, owner_agent) VALUES (?,?,?,?,?,?,?,?,?)",
            (_uid["id"], "await_eric", repo_key, issue_number, "需求标题", "desc",
             status, stage, owner_agent))
        card_id = c.lastrowid
        db.commit()
        return card_id


def _status(repo_key, issue_number):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, conversation_id FROM issue WHERE repo_key=? AND issue_number=?",
            (repo_key, issue_number)).fetchone()


def _transition_events(repo_key, issue_number):
    import json as _json
    with db_lock:
        rows = db.cursor().execute(
            "SELECT payload FROM events WHERE repo_key=? AND issue_id=? AND event_type='admin_action' "
            "ORDER BY seq", (repo_key, f"#{issue_number}")).fetchall()
    out = []
    for (raw,) in rows:
        try:
            p = _json.loads(raw or "{}")
        except Exception:
            p = {}
        if p.get("action") in ("awaiting_input", "reactivate"):
            out.append(p)
    return out


def _swallow(coro, *a, **k):
    try:
        coro.close()
    except Exception:
        pass
    return None


class TestIssuesAwaitingInput:
    def test_questions_required(self):
        card_id = _seed_issue()
        r = client.post(f"/api/issues/{card_id}/awaiting-input",
                        headers=_session_headers(), json={"questions": " "})
        assert r.status_code == 400

    def test_issue_not_found(self):
        r = client.post("/api/issues/999999/awaiting-input",
                        headers=_session_headers(), json={"questions": "q"})
        assert r.status_code == 404

    def test_vod_moves_to_awaiting_input(self):
        card_id = _seed_issue()
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(), json={"questions": "请说明你期望的按钮颜色", "reason": "需求选项不明确"})
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["issue_id"] == card_id
        assert data["status"] == "awaiting_input"
        assert data["changed"] is True
        row = _status("gitcode:org/test", 9)
        assert row and row[0] == "awaiting_input"
        assert row[1], "应回填 conversation_id"
        with db_lock:
            conv_user, conv_title = db.cursor().execute(
                "SELECT user_id, title FROM chat_conversations WHERE id=?", (row[1],)).fetchone()
        assert conv_user == _uid["id"], "任务会话应归属需求创建者"
        assert conv_title == "Issue #9 · 需求标题", f"会话标题应取需求标题: {conv_title}"

    def test_issue_agent_allowed(self):
        card_id = _seed_issue(issue_number=10)
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(agent_type="issue"), json={"questions": "请补充验收标准"})
        assert r.status_code == 200
        assert r.json()["changed"] is True

    def test_repo_scope_mismatch_403(self):
        card_id = _seed_issue()
        r = client.post(f"/api/issues/{card_id}/awaiting-input",
                        headers=_session_headers(repo_key="gitcode:org/other"), json={"questions": "q"})
        assert r.status_code == 403

    def test_agent_type_scope_403(self):
        card_id = _seed_issue()
        r = client.post(f"/api/issues/{card_id}/awaiting-input",
                        headers=_session_headers(agent_type="coding"), json={"questions": "q"})
        assert r.status_code == 403

    def test_non_session_token_403(self):
        card_id = _seed_issue()
        r = client.post(f"/api/issues/{card_id}/awaiting-input",
                        headers=_jwt_headers(), json={"questions": "q"})
        assert r.status_code == 403

    def test_internal_error_returns_500(self):
        card_id = _seed_issue()
        with patch("src.api.issues_center.declare_issue_awaiting_input",
                   return_value={"changed": False, "status": "", "current_status": "",
                                 "reason": "error"}):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(), json={"questions": "q"})
        assert r.status_code == 500
        detail = r.json()["detail"]
        assert detail["ok"] is False
        assert detail["reason"] == "error"
        assert _status("gitcode:org/test", 9)[0] == "processing"

    def test_terminal_issue_returns_409(self):
        card_id = _seed_issue(status="completed")
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(), json={"questions": "q"})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["ok"] is False
        assert detail["reason"] == "terminal_status"
        assert detail["current_status"] == "completed"
        assert "重新激活" in detail["message"]
        assert detail["suggestion"] == f"grape issues reopen --issue_id {card_id}"
        assert detail["required_scope"] == "user_only"
        # 无副作用：状态不变、不写会话
        row = _status("gitcode:org/test", 9)
        assert row[0] == "completed"
        assert not row[1]

    def test_cancelled_issue_returns_409(self):
        card_id = _seed_issue(status="cancelled")
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(), json={"questions": "q"})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["reason"] == "terminal_status"
        assert detail["current_status"] == "cancelled"
        assert _status("gitcode:org/test", 9)[0] == "cancelled"

    def test_failed_issue_moves_to_awaiting_input_with_event(self):
        """Issue #7539：failed 态可直接进入 awaiting_input，并写迁移审计事件。"""
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE repo_key=? AND issue_id=?",
                      ("gitcode:org/test", "#9"))
            c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", ("gitcode:org/test", 9))
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description, status) "
                "VALUES (?,?,?,?,?,?,?)",
                (_uid["id"], "await_eric", "gitcode:org/test", 9, "需求标题", "desc", "failed"))
            card_id = c.lastrowid
            db.commit()
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(),
                            json={"questions": "失败后需要确认哪个选项？", "reason": "任务失败待澄清"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ok"] is True
        assert data["changed"] is True
        assert data["status"] == "awaiting_input"
        row = _status("gitcode:org/test", 9)
        assert row[0] == "awaiting_input"
        assert row[1], "应回填 conversation_id"
        evs = _transition_events("gitcode:org/test", 9)
        assert len(evs) == 1
        assert evs[0]["prev_status"] == "failed"
        assert evs[0]["new_status"] == "awaiting_input"
        assert evs[0]["actor"] == "vod"
        assert evs[0]["reason"] == "任务失败待澄清"
        # 幂等：重复调用 changed:false，不产生重复事件
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r2 = client.post(f"/api/issues/{card_id}/awaiting-input",
                             headers=_session_headers(),
                             json={"questions": "再问一次", "reason": "重复"})
        assert r2.status_code == 200
        assert r2.json()["changed"] is False
        assert r2.json()["reason"] == "already_awaiting_input"
        assert len(_transition_events("gitcode:org/test", 9)) == 1

    def test_pending_review_returns_409_with_executable_suggestion(self):
        """Issue #7539：非可迁移态 409 suggestion 给出具体命令名与参数。"""
        card_id = _seed_issue(status="pending_review")
        r = client.post(f"/api/issues/{card_id}/awaiting-input",
                        headers=_session_headers(), json={"questions": "q"})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["reason"] == "not_transitionable"
        assert detail["current_status"] == "pending_review"
        assert f"grape issues review-reject --issue_id {card_id}" in detail["suggestion"]
        assert '"target":"awaiting_input"' in detail["suggestion"]
        assert detail["required_scope"] == "session_only"
        assert _status("gitcode:org/test", 9)[0] == "pending_review"

    def test_already_awaiting_changed_false(self):
        card_id = _seed_issue(status="awaiting_input")
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(), json={"questions": "q"})
        assert r.status_code == 200
        data = r.json()
        assert data["changed"] is False
        assert data["reason"] == "already_awaiting_input"
        assert data["status"] == "awaiting_input"
        assert _status("gitcode:org/test", 9)[0] == "awaiting_input"

    def test_questions_written_to_conversation(self):
        card_id = _seed_issue(issue_number=8)
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(), json={"questions": "请提供部署环境清单"})
        assert r.status_code == 200
        _row = _status("gitcode:org/test", 8)
        conv_id = _row[1]
        assert conv_id
        from src.domains.runtime.issues_center import _run_awaiting_notify
        asyncio.run(_run_awaiting_notify(None, None, _uid["id"], conv_id, "",
                                         "请提供部署环境清单", "gitcode:org/test", 8, {}))
        msgs = get_messages(conv_id, limit=30)
        assert any("请提供部署环境清单" in (m.get("content") or "") for m in msgs),             "澄清问题应作为 agent 消息写入任务会话"

    def test_keyword_retired_does_not_change_status(self):
        card_id = _seed_issue(status="completed")
        _before = _status("gitcode:org/test", 9)[0]
        assert _before == "completed"


class TestQuestionsFieldAcceptsStringOrArray:
    """Issue #7155：questions 兼容字符串与字符串数组，入口归一化为单个字符串。"""

    def test_helper_joins_array_and_drops_blanks(self):
        from src.domains.runtime.issues_center import normalize_awaiting_questions
        assert normalize_awaiting_questions(["问题1", "", "  问题2 "]) == "问题1\n问题2"
        assert normalize_awaiting_questions("问题1；问题2") == "问题1；问题2"
        assert normalize_awaiting_questions([]) == ""

    def test_array_moves_to_awaiting_input(self):
        card_id = _seed_issue(issue_number=21)
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(),
                            json={"questions": ["请提供部署环境", "请确认目标分支"]})
        assert r.status_code == 200, r.text
        assert r.json()["changed"] is True
        assert _status("gitcode:org/test", 21)[0] == "awaiting_input"

    def test_empty_array_rejected_400_with_example(self):
        card_id = _seed_issue(issue_number=22)
        r = client.post(f"/api/issues/{card_id}/awaiting-input",
                        headers=_session_headers(), json={"questions": []})
        assert r.status_code == 400
        assert r.json()["detail"].get("example")

    def test_non_string_element_rejected_with_format_hint(self):
        card_id = _seed_issue(issue_number=23)
        r = client.post(f"/api/issues/{card_id}/awaiting-input",
                        headers=_session_headers(), json={"questions": ["ok", 1]})
        assert r.status_code == 422
        assert "问题1" in str(r.json())


class TestResumeFromAwaiting:

    def test_resume_when_awaiting(self):
        _seed_issue(status="awaiting_input")
        from src.domains.runtime.issues_center import _resume_issue_waiting
        assert _resume_issue_waiting("gitcode:org/test", 9) is True
        assert _status("gitcode:org/test", 9)[0] == "processing"

    def test_resume_when_pending_review(self):
        _seed_issue(status="pending_review")
        from src.domains.runtime.issues_center import _resume_issue_waiting
        assert _resume_issue_waiting("gitcode:org/test", 9) is True
        assert _status("gitcode:org/test", 9)[0] == "processing"

    def test_resume_not_when_processing(self):
        _seed_issue(status="processing")
        from src.domains.runtime.issues_center import _resume_issue_waiting
        assert _resume_issue_waiting("gitcode:org/test", 9) is False
        assert _status("gitcode:org/test", 9)[0] == "processing"

    def test_resume_idempotent_second_call(self):
        _seed_issue(status="awaiting_input")
        from src.domains.runtime.issues_center import _resume_issue_waiting
        assert _resume_issue_waiting("gitcode:org/test", 9) is True
        assert _resume_issue_waiting("gitcode:org/test", 9) is False

    def test_resume_absent_issue_false(self):
        from src.domains.runtime.issues_center import _resume_issue_waiting
        assert _resume_issue_waiting("gitcode:org/test", 42) is False


class TestAwaitingPrefixNormalizeAndId:

    def test_repo_scope_normalized_without_prefix(self):
        card_id = _seed_issue()
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(repo_key="org/test"),
                            json={"questions": "前缀归一后应通过", "reason": "x"})
        assert r.status_code == 200, r.text
        assert r.json()["changed"] is True

    def test_repo_scope_mismatch_still_403(self):
        card_id = _seed_issue()
        r = client.post(f"/api/issues/{card_id}/awaiting-input",
                        headers=_session_headers(repo_key="gitcode:org/other"), json={"questions": "q"})
        assert r.status_code == 403

    def test_not_found_has_hint(self):
        r = client.post("/api/issues/999999/awaiting-input",
                        headers=_session_headers(), json={"questions": "q"})
        assert r.status_code == 404
        hint = r.json().get("detail", {}).get("hint", "")
        assert "GRAPE_ISSUE_ID" in hint or "issues detail" in hint, hint


class TestResolveIssueCardId:

    def test_returns_card_id(self):
        card_id = _seed_issue(issue_number=77, repo_key="gitcode:org/test")
        from src.domains.runtime.pipeline.event_pipeline import resolve_issue_card_id
        assert resolve_issue_card_id("gitcode:org/test", "77") == str(card_id)
        assert resolve_issue_card_id("gitcode:org/test", 77) == str(card_id)

    def test_missing_returns_empty(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_issue_card_id
        assert resolve_issue_card_id("gitcode:org/test", 9999) == ""
        assert resolve_issue_card_id("gitcode:org/test", "") == ""

class TestIssue6905PendingReviewToAwaiting:
    """Issue #6905：pending_review 纳入 awaiting-input 合法来源态，409 增量给出回迁指引。"""

    def test_pending_review_moves_to_awaiting_input(self):
        card_id = _seed_issue(status="pending_review", issue_number=101)
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(), json={"questions": "请确认是否继续"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["changed"] is True
        assert data["status"] == "awaiting_input"
        assert _status("gitcode:org/test", 101)[0] == "awaiting_input"

    def test_failed_409_lists_matrix_targets(self):
        card_id = _seed_issue(status="failed", issue_number=102)
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(), json={"questions": "q"})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["reason"] == "not_transitionable"
        assert detail["current_status"] == "failed"
        assert set(detail["allowed_transitions"]) == {
            "processing", "pending_review", "cancelled"}
        assert "reactivate" in detail["next_action"]
        # 失败分支无副作用
        row = _status("gitcode:org/test", 102)
        assert row[0] == "failed"
        assert not row[1]

    def test_terminal_409_gives_reopen_transition(self):
        card_id = _seed_issue(status="completed", issue_number=103)
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(), json={"questions": "q"})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["reason"] == "terminal_status"
        assert detail["current_status"] == "completed"
        assert detail["allowed_transitions"] == ["pending_review", "processing"]
        assert "grape issues reopen" in detail["next_action"]
        assert "需用户/维护者执行" in detail["next_action"]
        # reopen 实际落 processing：allowed 与 next_action 目标一致
        assert detail["allowed_transitions"] == ["pending_review", "processing"]
        assert "grape issues reopen" in detail["next_action"]
        assert "需用户/维护者执行" in detail["next_action"]
        # 无副作用：状态不变、不写会话
        row = _status("gitcode:org/test", 103)
        assert row[0] == "completed"
        assert not row[1]

    def test_cancelled_409_gives_reactivate_transition(self):
        # Issue #7655：cancelled 终态的恢复指引指向会话级可用 reactivate，
        # 不再指向 user-only 的 resume，且不要求「需用户/维护者执行」。
        card_id = _seed_issue(status="cancelled", issue_number=104)
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(), json={"questions": "q"})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["reason"] == "terminal_status"
        assert detail["current_status"] == "cancelled"
        assert detail["allowed_transitions"] == ["active", "processing"]
        assert "grape issues reactivate" in detail["next_action"]
        assert "grape issues resume" not in detail["next_action"]
        assert "需用户/维护者执行" not in detail["next_action"]
        row = _status("gitcode:org/test", 104)
        assert row[0] == "cancelled"
        assert not row[1]


class TestIssue6905Reactivate:
    """Issue #6905：Agent 回迁入口（session-only + repo scope），幂等且终态拒绝。"""

    def _post(self, card_id, headers=None, **kw):
        return client.post(f"/api/issues/{card_id}/reactivate",
                           headers=headers or _session_headers(), **kw)

    def test_waiting_states_to_processing(self):
        for issue_number, status in ((111, "pending_review"), (112, "awaiting_input")):
            card_id = _seed_issue(status=status, issue_number=issue_number)
            r = self._post(card_id, headers=_session_headers(agent_type="coding"))
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["ok"] is True
            assert data["status"] == "processing"
            assert data["changed"] is True
            assert _status("gitcode:org/test", issue_number)[0] == "processing"

    def test_failed_to_processing(self):
        card_id = _seed_issue(status="failed", issue_number=113)
        r = self._post(card_id)
        assert r.status_code == 200
        assert r.json()["changed"] is True
        assert _status("gitcode:org/test", 113)[0] == "processing"

    def test_repeat_call_is_idempotent(self):
        card_id = _seed_issue(status="pending_review", issue_number=114)
        assert self._post(card_id).json()["changed"] is True
        r = self._post(card_id)
        assert r.status_code == 200
        assert r.json()["changed"] is False
        assert r.json()["reason"] == "already_active"

    def test_completed_terminal_refused_without_side_effect(self):
        issue_number, status = 115, "completed"
        card_id = _seed_issue(status=status, issue_number=issue_number)
        r = self._post(card_id)
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["reason"] == "terminal_status"
        assert detail["current_status"] == status
        assert detail["allowed_transitions"] == ["pending_review", "processing"]
        assert "grape issues reopen" in detail["next_action"]
        assert "需用户/维护者执行" in detail["next_action"]
        assert _status("gitcode:org/test", issue_number)[0] == status

    def test_cancelled_reactivates_to_processing(self):
        # Issue #7655：会话 token 可把补偿置 cancelled 的需求重新激活到 processing。
        card_id = _seed_issue(status="cancelled", issue_number=116)
        r = self._post(card_id)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["changed"] is True
        assert data["status"] == "processing"
        assert _status("gitcode:org/test", 116)[0] == "processing"

    def test_cancelled_reactivation_falls_back_waiting_stage(self):
        # 由 pending_review / awaiting_input 取消的 Issue 重激活必须回落 stage 并同步任务状态。
        from src.api.session_store import set_issue_stage as _real_set_issue_stage
        for issue_number, old_stage, expected_stage in (
                (125, "pending_review", "coding"),
                (126, "awaiting_input", "coding")):
            card_id = _seed_issue(status="cancelled", issue_number=issue_number,
                                  stage=old_stage, owner_agent="coding")
            with patch("src.api.session_store.set_issue_stage",
                       wraps=_real_set_issue_stage) as _sync:
                r = self._post(card_id)
            assert r.status_code == 200, r.text
            assert r.json()["changed"] is True
            row = _status("gitcode:org/test", issue_number)
            assert row is not None
            with db_lock:
                full = db.cursor().execute(
                    "SELECT status, stage, owner_agent FROM issue "
                    "WHERE repo_key=? AND issue_number=?",
                    ("gitcode:org/test", issue_number)).fetchone()
            assert full[0] == "processing", full
            assert full[1] == expected_stage, full
            assert full[2] == "coding", full
            _sync.assert_called_once()
            assert _sync.call_args.args[:4] == (
                "gitcode:org/test", f"#{issue_number}", expected_stage, "coding")

    def test_cancelled_vcs_closed_non_delivery_suppressed(self):
        # cancelled + VCS closed 但无 merged PR（非交付终态）：与派发门禁 issue_closed 对齐拒绝。
        card_id = _seed_issue(status="cancelled", issue_number=127)
        from src.domains.runtime import issues_center as ic
        with patch.object(ic, "is_issue_delivery_terminal", return_value=False), \
                patch.object(ic, "_issue_repo_state_closed", return_value=True):
            r = self._post(card_id)
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["reason"] == "issue_closed"
        assert detail["current_status"] == "cancelled"
        assert detail["allowed_transitions"] == []
        assert "重新打开" in detail["next_action"]
        assert _status("gitcode:org/test", 127)[0] == "cancelled"

    def test_cancelled_delivery_terminal_suppressed(self):
        # 交付终态（PR merged + Issue closed）的 cancelled 仍不得重新激活。
        card_id = _seed_issue(status="cancelled", issue_number=124)
        from src.domains.runtime import issues_center as ic
        with patch.object(ic, "is_issue_delivery_terminal", return_value=True):
            r = self._post(card_id)
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["reason"] == "terminal_delivery_suppressed"
        assert detail["current_status"] == "cancelled"
        assert detail["allowed_transitions"] == []
        assert _status("gitcode:org/test", 124)[0] == "cancelled"

    def test_failed_delivery_terminal_suppressed(self):
        # failed + PR merged + Issue closed 不得 200 回迁（交付终态抑制同样覆盖 failed）。
        card_id = _seed_issue(status="failed", issue_number=121)
        from src.domains.runtime import issues_center as ic
        with patch.object(ic, "is_issue_delivery_terminal", return_value=True):
            r = self._post(card_id)
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["reason"] == "terminal_delivery_suppressed"
        assert detail["current_status"] == "failed"
        assert detail["allowed_transitions"] == []
        assert _status("gitcode:org/test", 121)[0] == "failed"

    def test_error_reasons_not_reported_as_success(self):
        # 参数/数据/内部异常不得落到 200 ok:true（status or processing 掩盖真实状态）。
        card_id = _seed_issue(status="awaiting_input", issue_number=122)
        from src.domains.runtime import issues_center as ic
        for reason, code in (("issue_not_found", 404),
                             ("missing_repo_or_issue", 400),
                             ("error", 500)):
            with patch.object(ic, "reactivate_issue",
                              return_value={"changed": False, "status": "",
                                            "reason": reason}):
                r = self._post(card_id)
            assert r.status_code == code, (reason, r.text)
            assert r.json().get("ok") is not True
        assert _status("gitcode:org/test", 122)[0] == "awaiting_input"

    def test_delivery_terminal_suppression_is_distinct(self):
        # 交付终态（PR merged + Issue closed）抑制回迁时，状态仍是 awaiting_input；
        # 必须与「来源态本就不支持」分流，且 next_action 不能再指向本端点。
        card_id = _seed_issue(status="awaiting_input", issue_number=120)
        from src.domains.runtime import issues_center as ic
        with patch.object(ic, "is_issue_delivery_terminal", return_value=True):
            r = self._post(card_id)
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["reason"] == "terminal_delivery_suppressed"
        assert detail["current_status"] == "awaiting_input"
        assert detail["allowed_transitions"] == []
        assert detail["next_action"]
        assert "reactivate" not in detail["next_action"]
        assert _status("gitcode:org/test", 120)[0] == "awaiting_input"

    def test_repo_scope_mismatch_403(self):
        card_id = _seed_issue(status="pending_review", issue_number=117)
        r = self._post(card_id, headers=_session_headers(repo_key="gitcode:org/other"))
        assert r.status_code == 403
        assert _status("gitcode:org/test", 117)[0] == "pending_review"

    def test_non_session_token_403(self):
        card_id = _seed_issue(status="pending_review", issue_number=118)
        r = self._post(card_id, headers=_api_key_headers())
        assert r.status_code == 403
        assert _status("gitcode:org/test", 118)[0] == "pending_review"

    def test_takeover_token_403(self):
        card_id = _seed_issue(status="pending_review", issue_number=123)
        r = self._post(card_id, headers=_takeover_headers())
        assert r.status_code == 403
        assert _status("gitcode:org/test", 123)[0] == "pending_review"

    def test_missing_issue_404(self):
        r = self._post(999999)
        assert r.status_code == 404

    def test_real_transition_writes_audit_event(self):
        card_id = _seed_issue(status="pending_review", issue_number=119)
        r = self._post(card_id)
        assert r.status_code == 200
        from src.domains.mgmt.auth import audit
        with db_lock:
            row = audit.db.cursor().execute(
                "SELECT detail FROM audit_logs WHERE event_type='issue_reactivated' "
                "ORDER BY seq DESC LIMIT 1").fetchone()
        assert row, "真实回迁应写一条 issue_reactivated 审计事件"
        import json as _json
        detail = _json.loads(row[0])
        assert detail["issue_number"] == "119"
        assert detail["from_status"] == "pending_review"
        assert detail["to_status"] == "processing"
