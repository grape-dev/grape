"""Issue #7539: failed 态会话恢复入口 issues reactivate 回归测试。

覆盖：
- failed → processing 成功、changed:true、写含 prev_status/actor/reason 的审计事件；
- 幂等：重复调用 changed:false reason=already_processing，不重复写事件；
- completed/cancelled/pending_review 返回 409 且 suggestion 带可执行命令参数；
- 仅会话 token、repo 作用域匹配、agent_type 按绑定场景节点动态校验；
- awaiting-input 放开 failed → awaiting_input 后 409 恢复指引可执行。
"""
import json
import os
import uuid

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient
from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

_REPO_KEY = "gitcode:org/iss7539"
_REPO = "org/iss7539"
_uid = None
_BOT_TOKEN = "bot_7539_token"


def _session_headers(repo_key=_REPO_KEY, agent_type="vod"):
    from src.kernel.auth_sdk import auth_token
    tok = auth_token.issue_session_token(
        session_key=f"i7539-{uuid.uuid4().hex}", repo_key=repo_key,
        agent_type=agent_type, user_id=(_uid["id"] if _uid else 0))
    return {"Authorization": f"Bearer {tok}"}


def _jwt_headers():
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    tok = create_access_token(_uid["id"], _uid["username"], get_token_version(_uid["id"]))
    return {"Authorization": f"Bearer {tok}"}


def setup_module():
    global _uid
    from src.api.db_setup import init_database
    init_database()
    _uid = grape_account_db.create_grape_account("i7539_user", email=None, password="pw123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("i7539_user")
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, webhook_id, bot_gitcode_token) "
            "VALUES (?,?,?,?,?,?)", (_REPO_KEY, "org", "iss7539", "org/iss7539", 1, _BOT_TOKEN))
        db.commit()


def teardown_module():
    if _uid:
        grape_account_db.soft_delete_account(_uid["id"])
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO_KEY,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (_REPO_KEY,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (_REPO_KEY,))
        db.commit()


def _seed_issue(status="failed", issue_number=101, scene_id="", stage="vod",
                owner_agent="vod"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id=?",
                  (_REPO_KEY, f"#{issue_number}"))
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                  (_REPO_KEY, issue_number))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, scene_id, stage, owner_agent) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (_uid["id"], "i7539_eric", _REPO_KEY, issue_number, "失败恢复", "d",
             status, scene_id, stage, owner_agent))
        card_id = c.lastrowid
        db.commit()
        return card_id


def _status(issue_number=101):
    with db_lock:
        return db.cursor().execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
            (_REPO_KEY, issue_number)).fetchone()[0]


def _issue_row(issue_number=101):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, stage, owner_agent FROM issue WHERE repo_key=? AND issue_number=?",
            (_REPO_KEY, issue_number)).fetchone()


def _transition_events(issue_number=101):
    with db_lock:
        rows = db.cursor().execute(
            "SELECT payload FROM events WHERE repo_key=? AND issue_id=? AND event_type='admin_action' "
            "ORDER BY seq", (_REPO_KEY, f"#{issue_number}")).fetchall()
    out = []
    for (raw,) in rows:
        try:
            p = json.loads(raw or "{}")
        except Exception:
            p = {}
        if p.get("action") == "reactivate":
            out.append(p)
    return out


class TestReactivate:
    def test_failed_to_processing_with_event(self):
        card_id = _seed_issue(status="failed")
        r = client.post(f"/api/issues/{card_id}/recover-failed",
                        headers=_session_headers(),
                        json={"reason": "任务失败后继续澄清"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data == {"ok": True, "issue_id": card_id, "status": "processing",
                        "changed": True, "reason": ""}
        assert _status() == "processing"
        evs = _transition_events()
        assert len(evs) == 1
        assert evs[0]["prev_status"] == "failed"
        assert evs[0]["new_status"] == "processing"
        assert evs[0]["actor"] == "vod"
        assert evs[0]["reason"] == "任务失败后继续澄清"

    def test_reactivate_clears_stale_stage_and_owner(self):
        card_id = _seed_issue(status="failed", stage="done", owner_agent="coding")
        r = client.post(f"/api/issues/{card_id}/recover-failed",
                        headers=_session_headers(), json={"reason": "retry"})
        assert r.status_code == 200, r.text
        assert _issue_row() == ("processing", "", "")

    def test_idempotent_second_call_no_duplicate_event(self):
        card_id = _seed_issue(status="failed")
        r1 = client.post(f"/api/issues/{card_id}/recover-failed",
                         headers=_session_headers(), json={"reason": "first"})
        assert r1.status_code == 200 and r1.json()["changed"] is True
        r2 = client.post(f"/api/issues/{card_id}/recover-failed",
                         headers=_session_headers(), json={"reason": "second"})
        assert r2.status_code == 200
        assert r2.json()["changed"] is False
        assert r2.json()["reason"] == "already_processing"
        assert r2.json()["status"] == "processing"
        assert len(_transition_events()) == 1

    def test_completed_returns_409_with_suggestion(self):
        card_id = _seed_issue(status="completed")
        r = client.post(f"/api/issues/{card_id}/recover-failed",
                        headers=_session_headers(), json={})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["ok"] is False
        assert detail["reason"] == "terminal_status"
        assert detail["current_status"] == "completed"
        assert detail["suggestion"] == f"grape issues reopen --issue_id {card_id}"
        assert detail["required_scope"] == "user_only"
        assert _status() == "completed"
        assert _transition_events() == []

    def test_cancelled_returns_409_with_suggestion(self):
        card_id = _seed_issue(status="cancelled")
        r = client.post(f"/api/issues/{card_id}/recover-failed",
                        headers=_session_headers(), json={})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["reason"] == "terminal_status"
        assert detail["current_status"] == "cancelled"
        assert detail["suggestion"] == f"grape issues resume --issue_id {card_id}"
        assert detail["required_scope"] == "user_only"
        assert _status() == "cancelled"

    def test_pending_review_returns_409_with_suggestion(self):
        card_id = _seed_issue(status="pending_review")
        r = client.post(f"/api/issues/{card_id}/recover-failed",
                        headers=_session_headers(), json={})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["reason"] == "not_transitionable"
        assert detail["current_status"] == "pending_review"
        assert f"grape issues review-reject --issue_id {card_id}" in detail["suggestion"]
        assert '"target":"awaiting_input"' in detail["suggestion"]
        assert detail["required_scope"] == "session_only"
        assert _status() == "pending_review"

    def test_non_session_token_403(self):
        card_id = _seed_issue(status="failed")
        r = client.post(f"/api/issues/{card_id}/recover-failed",
                        headers=_jwt_headers(), json={})
        assert r.status_code == 403
        assert _status() == "failed"

    def test_internal_error_returns_500(self):
        card_id = _seed_issue(status="failed")
        from unittest.mock import patch
        with patch("src.domains.runtime.issues_center.reactivate_issue_from_failed",
                   return_value={"changed": False, "status": "", "current_status": "",
                                 "reason": "error"}):
            r = client.post(f"/api/issues/{card_id}/recover-failed",
                            headers=_session_headers(), json={})
        assert r.status_code == 500
        detail = r.json()["detail"]
        assert detail["ok"] is False
        assert detail["reason"] == "error"
        assert _status() == "failed"

    def test_repo_scope_mismatch_403(self):
        card_id = _seed_issue(status="failed")
        r = client.post(f"/api/issues/{card_id}/recover-failed",
                        headers=_session_headers(repo_key="gitcode:org/other"), json={})
        assert r.status_code == 403
        assert _status() == "failed"

    def test_agent_type_outside_scope_403(self):
        card_id = _seed_issue(status="failed", scene_id="")
        r = client.post(f"/api/issues/{card_id}/recover-failed",
                        headers=_session_headers(agent_type="coding"), json={})
        assert r.status_code == 403
        assert _status() == "failed"

    def test_bound_scene_node_agent_allowed(self):
        from src.domains.mgmt.pipeline_config import create_custom_scene, invalidate_scene_cache
        scene_id = f"i7539-{uuid.uuid4().hex[:8]}"
        invalidate_scene_cache()
        create_custom_scene(
            scene_id=scene_id, name="7539 scene", description="d", repo_key=_REPO_KEY,
            nodes=[
                {"id": "vod", "skill": "vod", "mode": "emit", "next": "coding"},
                {"id": "coding", "skill": "coding", "mode": "emit", "next": "done"},
            ])
        card_id = _seed_issue(status="failed", scene_id=scene_id)
        r = client.post(f"/api/issues/{card_id}/recover-failed",
                        headers=_session_headers(agent_type="coding"), json={"reason": "retry"})
        assert r.status_code == 200, r.text
        assert r.json()["changed"] is True
        assert _status() == "processing"

    def test_unknown_issue_404(self):
        r = client.post("/api/issues/9999999/recover-failed",
                        headers=_session_headers(), json={})
        assert r.status_code == 404
        assert r.json()["detail"]["reason"] == "issue_not_found"

    def test_bound_scene_node_agent_allowed_on_awaiting_input(self):
        from unittest.mock import patch
        from src.domains.mgmt.pipeline_config import create_custom_scene, invalidate_scene_cache
        from src.domains.runtime.routes import issues as issues_mod
        scene_id = f"i7539-{uuid.uuid4().hex[:8]}"
        invalidate_scene_cache()
        create_custom_scene(
            scene_id=scene_id, name="7539 scene awaiting", description="d", repo_key=_REPO_KEY,
            nodes=[
                {"id": "vod", "skill": "vod", "mode": "emit", "next": "coding"},
                {"id": "coding", "skill": "coding", "mode": "emit", "next": "done"},
            ])
        card_id = _seed_issue(status="processing", issue_number=102, scene_id=scene_id)
        with patch.object(issues_mod.asyncio, "create_task", side_effect=lambda c, *a, **k: c.close()):
            r = client.post(f"/api/issues/{card_id}/awaiting-input",
                            headers=_session_headers(agent_type="coding"),
                            json={"questions": "请补充验收标准"})
        assert r.status_code == 200, r.text
        assert r.json()["changed"] is True
        assert _status(102) == "awaiting_input"

    def test_admin_action_does_not_pollute_latest_event_aggregation(self):
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.issues_center import _issue_latest_event_status_by_agent
        card_id = _seed_issue(status="processing", issue_number=103)
        append_event(repo_key=_REPO_KEY, event_type="a2a_event", title="coding done",
                     issue_id="#103", agent_type="coding", status="completed")
        append_event(repo_key=_REPO_KEY, event_type="admin_action", title="audit",
                     issue_id="#103", agent_type="vod", status="completed",
                     payload={"action": "awaiting_input"})
        latest = _issue_latest_event_status_by_agent(_REPO_KEY, "#103")
        assert latest.get("coding") == "completed"
        assert "vod" not in latest

    def test_resume_ignores_admin_action_when_picking_last_completed_agent(self):
        from unittest.mock import patch
        from src.domains.runtime import issue_resume
        card_id = _seed_issue(status="cancelled", issue_number=104)
        events = [
            {"event_type": "a2a_event", "status": "completed", "agent_type": "coding"},
            {"event_type": "admin_action", "status": "completed", "agent_type": "vod"},
        ]
        nodes = [{"id": "vod", "next": "coding"},
                 {"id": "coding", "next": "qa"},
                 {"id": "qa", "next": "done"}]
        with patch.object(issue_resume, "get_events", return_value=events), \
                patch.object(issue_resume, "get_issue_scene", return_value=("default",)), \
                patch.object(issue_resume, "get_pipeline_config",
                             return_value={"nodes": nodes}), \
                patch.object(issue_resume, "set_issue_stage"), \
                patch.object(issue_resume, "replay_terminal_comments",
                             return_value={"replayed": 0}), \
                patch.object(issue_resume, "resolve_a2a_base", return_value="http://a2a.test"), \
                patch("urllib.request.urlopen"):
            out = issue_resume.issue_resume_core(_REPO_KEY, 104)
        assert out["resume_stage"] == "qa"
