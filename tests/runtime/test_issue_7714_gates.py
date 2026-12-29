"""Issue #7714 gates: intake dedup, process follow-up close, PR base guard,
dashboard dev_scene consistency."""
import os
import sys

import pytest
from fastapi import HTTPException

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime import issues_center as ics
from src.api.db_setup import init_database
from src.domains.runtime import issue_intake
from src.kernel.session_manager import db, db_lock

init_database()

REPO_KEY = "gitcode:intake7714/gates"
OWNER = "intake7714"
REPO = "gates"
USER = {"id": 1, "username": "u7714", "auth_type": "internal", "token": "tok7714"}


def _clean_repo():
    with db_lock:
        c = db.cursor()
        for table in ("issue", "issue_state", "events", "agent_tasks",
                      "grape_t_pr_issue_auto_close"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


def _seed_issue(num, title, description="d", status="active"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO_KEY, num))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, vcs_exists) VALUES (?,?,?,?,?,?,?,1)",
            (0, "grape_bot", REPO_KEY, num, title, description, status))
        db.commit()


def _seed_task(num, status):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, "
            "status, repo_key, issue_id, agent_type) VALUES (?,?,0,?,?,?,?,?)",
            (f"t7714-{num}-{status}", "s7714", "p", status, REPO_KEY,
             f"#{num}", "coding"))
        db.commit()


def _issue_row(num):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, completed_reason, parent_issue_number, parent_issue_id "
            "FROM issue WHERE repo_key=? AND issue_number=?", (REPO_KEY, num)).fetchone()


@pytest.fixture(autouse=True)
def _clean():
    _clean_repo()
    yield
    _clean_repo()


# ===== 1. intake normalization / refs / duplicate merge =====

def test_normalize_title_and_refs():
    assert issue_intake.normalize_title("修复 登录（超时）!") == \
        issue_intake.normalize_title("修复登录(超时)")
    refs = issue_intake.extract_intake_refs(
        "同题转交单", "反馈ID：123 关联需求 #456\n原 PR: #88")
    assert refs["feedback_numbers"] == [123]
    assert refs["demand_numbers"] == [456]
    assert refs["pr_numbers"] == [88]


def test_same_title_second_ticket_merges_into_open_issue(monkeypatch):
    _seed_issue(100, "修复登录 超时问题", status="active")
    commented = []

    class _FakeClient:
        def post_issue_comment(self, num, body):
            commented.append((num, body))
            return {"id": 1}

    monkeypatch.setattr(
        "src.domains.runtime.issues_center._pr_vcs_client",
        lambda repo_key: _FakeClient())
    body = ics.TaskCreateBody(
        repo_key=f"{OWNER}/{REPO}",
        title="修复登录超时问题！",
        description="同题第二单")
    result = __import__("asyncio").run(ics.create_task_via_issue(body, USER))
    assert result["ok"] is True
    assert result["created"] is False
    assert result["merged"] is True
    assert result["issue_number"] == 100
    assert result["merged_into"] == 100
    assert result["matched_by"] == "title_normalized"
    assert result["merge_note_posted"] is True
    assert commented and commented[0][0] == 100
    assert "并入" in commented[0][1]


def test_merge_note_vcs_error_reports_not_posted(monkeypatch):
    _seed_issue(104, "修复登录 超时问题", status="active")

    class _FakeClient:
        def post_issue_comment(self, num, body):
            return {"error": "upstream down"}

    monkeypatch.setattr(
        "src.domains.runtime.issues_center._pr_vcs_client",
        lambda repo_key: _FakeClient())
    body = ics.TaskCreateBody(
        repo_key=f"{OWNER}/{REPO}",
        title="修复登录超时问题",
        description="同题第二单")
    result = __import__("asyncio").run(ics.create_task_via_issue(body, USER))
    assert result["merged"] is True
    assert result["merge_note_posted"] is False
    assert "回写失败" in result["message"]


def test_feedback_reference_merges_into_open_issue(monkeypatch):
    _seed_issue(101, "完全不同的标题", description="来源：反馈ID：888", status="processing")
    monkeypatch.setattr(
        "src.domains.runtime.issues_center._pr_vcs_client", lambda repo_key: None)
    body = ics.TaskCreateBody(
        repo_key=f"{OWNER}/{REPO}",
        title="另一条反馈",
        description="关联反馈 #888")
    result = __import__("asyncio").run(ics.create_task_via_issue(body, USER))
    assert result["merged"] is True
    assert result["issue_number"] == 101
    assert result["matched_by"] == "feedback"
    assert result["merge_note_posted"] is False


@pytest.mark.parametrize("status", ["awaiting_input", "pending_review"])
def test_same_title_waits_open_when_latest_task_completed(status):
    _seed_issue(102, "修复登录 超时问题", status=status)
    _seed_task(102, "completed")
    dup = issue_intake.find_open_duplicate(REPO_KEY, "修复登录超时问题")
    assert dup is not None
    assert dup["issue_number"] == 102


def test_same_title_skips_issue_when_latest_task_failed():
    _seed_issue(103, "修复登录 超时问题", status="active")
    _seed_task(103, "failed")
    assert issue_intake.find_open_duplicate(REPO_KEY, "修复登录超时问题") is None


def test_same_title_skips_issue_missing_in_vcs():
    _seed_issue(105, "修复登录 超时问题", status="active")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE issue SET vcs_exists=0 WHERE repo_key=? AND issue_number=?",
                  (REPO_KEY, 105))
        db.commit()
    assert issue_intake.find_open_duplicate(REPO_KEY, "修复登录超时问题") is None


# ===== 2. process follow-up attach + PR terminal auto-close =====

def test_process_followup_attaches_and_autocloses_on_merge(monkeypatch):
    _seed_issue(200, "PR #12 失败排查", description="原 PR: #12 关联目标单 #100")
    attached = issue_intake.attach_process_followup(
        REPO_KEY, 200, "PR #12 失败排查", "原 PR: #12 关联目标单 #100")
    assert attached["attached"] is True
    assert attached["target_issue"] == 100
    assert attached["target_pr"] == 12
    row = _issue_row(200)
    assert int(row[2] or 0) == 100
    assert row[3] == "#100"

    closed_vcs = []
    monkeypatch.setattr(issue_intake, "_close_issue_vcs",
                        lambda repo_key, num: closed_vcs.append(str(num)) or True)
    res = issue_intake.close_process_followups_for_pr(
        REPO_KEY, 12, terminal_state="merged")
    assert res["closed"] == ["200"]
    assert closed_vcs == ["200"]
    row = _issue_row(200)
    assert row[0] == "completed"
    assert row[1] == "target_pr_merged"
    # idempotent: second terminal event does not re-close
    res2 = issue_intake.close_process_followups_for_pr(
        REPO_KEY, 12, terminal_state="merged")
    assert res2["closed"] == []


def test_process_followup_vcs_close_error_reports_failed(monkeypatch):
    _seed_issue(206, "PR #16 失败排查", description="原 PR: #16", status="active")

    class _FakeClient:
        def close_issue(self, num):
            return {"error": "upstream rejected"}

    monkeypatch.setattr(
        "src.domains.runtime.issues_center._pr_vcs_client",
        lambda repo_key: _FakeClient())
    res = issue_intake.close_process_followups_for_pr(
        REPO_KEY, 16, terminal_state="merged")
    assert res["closed"] == []
    assert res["failed"] == ["206"]
    assert _issue_row(206)[0] == "active"


def test_process_followup_autocloses_on_pr_closed(monkeypatch):
    _seed_issue(201, "告警跟进",
                description="PR 链接 https://example/repo/pull/13")
    closed_vcs = []
    monkeypatch.setattr(issue_intake, "_close_issue_vcs",
                        lambda repo_key, num: closed_vcs.append(str(num)) or True)
    res = issue_intake.close_process_followups_for_pr(
        REPO_KEY, 13, terminal_state="closed")
    assert res["closed"] == ["201"]
    assert _issue_row(201)[0] == "completed"
    assert _issue_row(201)[1] == "target_pr_closed"
    assert closed_vcs == ["201"]


@pytest.mark.parametrize("title", ["登录异常处理", "订单失败处理", "登录异常排查"])
def test_common_titles_are_not_process_followups(title):
    info = issue_intake.classify_process_issue(title, "参考 PR #13")
    assert info["is_process"] is False


def test_normal_issue_with_pr_reference_not_autoclosed(monkeypatch):
    _seed_issue(204, "登录异常处理", description="参考 PR #13")
    closed_vcs = []
    monkeypatch.setattr(issue_intake, "_close_issue_vcs",
                        lambda repo_key, num: closed_vcs.append(str(num)) or True)
    res = issue_intake.close_process_followups_for_pr(
        REPO_KEY, 13, terminal_state="merged")
    assert res["closed"] == []
    assert closed_vcs == []
    assert _issue_row(204)[0] == "active"


def test_process_followup_autocloses_via_target_issue_on_pr_closed(monkeypatch):
    _seed_issue(100, "目标任务", status="active")
    _seed_issue(202, "告警跟进", description="关联目标单 #100", status="active")
    info = issue_intake.attach_process_followup(
        REPO_KEY, 202, "告警跟进", "关联目标单 #100")
    assert info["attached"] is True
    assert info["target_issue"] == 100
    from src.domains.runtime.pr_issue_auto_close import register_pending_close
    assert register_pending_close(REPO_KEY, 14, ["100"]) == 1
    closed_vcs = []
    monkeypatch.setattr(issue_intake, "_close_issue_vcs",
                        lambda repo_key, num: closed_vcs.append(str(num)) or True)
    res = issue_intake.close_process_followups_for_pr(
        REPO_KEY, 14, terminal_state="closed")
    assert res["closed"] == ["202"]
    assert _issue_row(202)[0] == "completed"
    assert _issue_row(202)[1] == "target_pr_closed"
    assert closed_vcs == ["202"]


# ===== 3. PR base guard =====

def test_pr_base_guard_rejects_mismatch_before_upstream(monkeypatch):
    user = {"id": 1, "username": "u", "auth_type": "session_token",
            "session_key": "t7714", "repo_key": REPO_KEY, "agent_type": "coding"}
    monkeypatch.setattr(
        "src.domains.runtime.vcs.pr_base_guard.resolve_expected_base",
        lambda repo_key, _user: ("dev-zrr", 7))
    import src.api.git_repo_api as gra
    calls = []
    monkeypatch.setattr(gra, "_release_guard_reject", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_vcs_req", lambda *a, **k: calls.append(a) or {"number": 1})
    with pytest.raises(HTTPException) as ei:
        gra.create_pull(OWNER, REPO, gra.PRCreateBody(
            title="feat: #7 test", head="feat/issue-7", base="ldw"), user, "gitcode")
    assert ei.value.status_code == 409
    assert ei.value.detail["error_code"] == "PR_BASE_WORK_BRANCH_MISMATCH"
    assert ei.value.detail["expected_base"] == "dev-zrr"
    assert ei.value.detail["actual_base"] == "ldw"
    assert calls == []


def test_pr_base_guard_allows_matching_base(monkeypatch):
    user = {"id": 1, "username": "u", "auth_type": "session_token",
            "session_key": "t7714", "repo_key": REPO_KEY, "agent_type": "coding"}
    monkeypatch.setattr(
        "src.domains.runtime.vcs.pr_base_guard.resolve_expected_base",
        lambda repo_key, _user: ("dev-zrr", 7))
    import src.api.git_repo_api as gra
    calls = []
    monkeypatch.setattr(gra, "_release_guard_reject", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(gra, "_vcs_req",
                        lambda *a, **k: calls.append(a) or {"number": 9})
    resp = gra.create_pull(OWNER, REPO, gra.PRCreateBody(
        title="feat: #7 test", head="feat/issue-7", base="dev-zrr"), user, "gitcode")
    assert resp["number"] == 9
    assert calls


# ===== 4. dashboard dev_scene read/write consistency =====

def test_dashboard_dev_scene_matches_persisted_default_scene(monkeypatch):
    from src.domains.mgmt.user import db as mgmt_db
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        db.commit()
    mgmt_db.set_repo_scene(REPO_KEY, "scene-new")
    # Validation hook: scene exists and is active.
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.get_pipeline_config",
        lambda scene_id, repo_key=None, use_cache=True: {
            "id": scene_id, "nodes": [], "fallback": False})
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.get_scenes",
        lambda repo_key=None: [{"id": "scene-new", "name": "new"},
                               {"id": "scene-old", "name": "old"}])
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.get_pipeline_config",
        lambda scene_id, repo_key=None: {"id": scene_id, "nodes": []})
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    from src.domains.insight.routes import dashboard as dash
    monkeypatch.setattr(
        "src.domains.mgmt.public.get_repo_scene", mgmt_db.get_repo_scene)
    result = dash.get_dashboard(
        OWNER, REPO, user={"id": 1, "username": "u7714", "org_id": 0})
    assert result["dev_scene"] == "scene-new"

def test_process_followup_attach_on_local_card_creation(monkeypatch):
    _seed_issue(100, "目标任务", status="active")
    monkeypatch.setattr(
        "src.domains.runtime.issues_center._pr_vcs_client", lambda repo_key: None)
    card_id = ics.ensure_issue_task(
        REPO_KEY, 203, title="PR #15 失败排查",
        description="原 PR: #15 关联目标单 #100")
    assert card_id
    row = _issue_row(203)
    assert int(row[2] or 0) == 100


def test_pr_base_guard_skips_session_without_task_issue(monkeypatch):
    user = {"id": 1, "username": "u", "auth_type": "session_token",
            "session_key": "t7714", "repo_key": REPO_KEY, "agent_type": "coding"}
    monkeypatch.setattr(
        "src.domains.runtime.vcs.pr_base_guard.resolve_expected_base",
        lambda repo_key, _user: ("", None))
    out = __import__(
        "src.domains.runtime.vcs.pr_base_guard", fromlist=["check_pr_base"]
    ).check_pr_base(REPO_KEY, "ldw", user)
    assert out["ok"] is True


def test_pr_base_guard_allows_explicit_override(monkeypatch):
    user = {"id": 1, "username": "u", "auth_type": "session_token",
            "session_key": "t7714", "repo_key": REPO_KEY, "agent_type": "coding"}
    monkeypatch.setattr(
        "src.domains.runtime.vcs.pr_base_guard.resolve_expected_base",
        lambda repo_key, _user: ("weekly-mys", 7))
    out = __import__(
        "src.domains.runtime.vcs.pr_base_guard", fromlist=["check_pr_base"]
    ).check_pr_base(REPO_KEY, "main", user, allow_base_override=True)
    assert out["ok"] is True


def test_dashboard_dev_scene_uses_recommend_fallback(monkeypatch):
    from src.domains.mgmt.user import db as mgmt_db
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        db.commit()
    monkeypatch.setattr(mgmt_db, "get_repo_scene", lambda repo_key: "")
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.get_scenes",
        lambda repo_key=None: [{"id": "scene-first", "name": "first"},
                               {"id": "scene-fallback", "name": "fallback"}])
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.get_pipeline_config",
        lambda scene_id, repo_key=None, **kw: {"id": scene_id, "nodes": []})
    monkeypatch.setattr(
        "src.domains.mgmt.public.get_repo_scene", lambda repo_key: "")
    monkeypatch.setattr(
        "src.domains.mgmt.public.scene_recommend_config",
        lambda repo_key: {"fallback_scene": "scene-fallback", "rules": []})
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    from src.domains.insight.routes import dashboard as dash
    result = dash.get_dashboard(
        OWNER, REPO, user={"id": 1, "username": "u7714", "org_id": 0})
    assert result["dev_scene"] == "scene-fallback"
    assert result["dev_scene_source"] == "recommend_fallback"
