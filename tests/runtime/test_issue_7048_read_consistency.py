import os
import uuid

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.runtime.vcs import pr_resync
from src.domains.runtime.vcs.event_types import resolve_event_title
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

REPO_KEY = "gitcode:org/test7048"
OWNER, REPO = "org", "test7048"
_NEW = "92f0e9000000000000000000000000000000000000"
_OLD = "f9cc2200000000000000000000000000000000aaaa"


def setup_module():
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _session_headers():
    from src.kernel.auth_sdk import auth_token
    tok = auth_token.issue_session_token(
        session_key=f"i7048-{uuid.uuid4().hex}", repo_key=REPO_KEY,
        agent_type="coding", user_id=0)
    return {"Authorization": f"Bearer {tok}"}


def _seed_issue(number, title, body, status="completed"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO_KEY, number))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) VALUES (0,'',?,?,?,?,?,?,?)",
            (REPO_KEY, number, title, body, status, "vod", "vod"))
        db.commit()



def test_a2a_event_title_falls_back_to_type_mapping():
    assert resolve_event_title("a2a_event", "") == "A2A 派发"


def test_a2a_event_rejects_failure_receipt_title():
    wrong = "流水线节点执行失败，请及时跟进。\n\nIssue：#1"
    assert resolve_event_title("a2a_event", wrong) == "A2A 派发"


def test_runtime_blocked_keeps_failure_receipt_title():
    receipt = "流水线节点执行失败，请及时跟进。"
    assert resolve_event_title("runtime_blocked", receipt) == receipt



def test_head_sync_refreshes_sha_without_not_resynced():
    detail = {"head": {"ref": "feat/issue-7048", "sha": _OLD}}
    out = pr_resync.apply_head_sync(detail, _NEW, "feat/issue-7048", True)
    assert out["head"]["sha"] == _NEW
    assert out["head_sha_refreshed"] is True
    assert out["stale"]["head_stale_reason"] == "head_sha_mismatch"
    assert "not_resynced" not in out
    assert "pulls refresh" in out["resync_hint"]


def test_head_sync_branch_missing_marks_not_resynced():
    detail = {"head": {"ref": "feat/issue-7048", "sha": _OLD}}
    out = pr_resync.apply_head_sync(detail, "", "feat/issue-7048", False)
    assert out["head"]["sha"] == _OLD
    assert out["not_resynced"] is True
    assert "head_sha_refreshed" not in out


def test_head_unresolved_marks_not_resynced():
    detail = {"head": {"ref": "feat/issue-7048", "sha": _OLD}}
    out = pr_resync.mark_head_unresolved(detail)
    assert out["not_resynced"] is True
    assert out["head"]["sha"] == _OLD
    assert "pulls refresh" in out["resync_hint"]



def test_closed_issue_detail_has_title_and_body():
    _seed_issue(704801, "关闭单标题", "关闭单正文", status="completed")
    r = client.get(f"/api/issues/{OWNER}/{REPO}/704801", headers=_session_headers())
    assert r.status_code == 200, r.text[:400]
    out = r.json()
    assert out["title"] == "关闭单标题"
    assert out["body"] == "关闭单正文"
    assert out["task_description"] == "关闭单正文"



def _seed_task(issue_id, status="running", created_at=None):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=? AND issue_id IN (?,?)",
                  (REPO_KEY, issue_id, issue_id.lstrip("#")))
        if created_at:
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
                "repo_key, agent_type, prompt, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"t_{uuid.uuid4().hex}", "s", 1, 0, issue_id, REPO_KEY, "coding", "", status,
                 created_at))
        else:
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
                "repo_key, agent_type, prompt, status) VALUES (?,?,?,?,?,?,?,?,?)",
                (f"t_{uuid.uuid4().hex}", "s", 1, 0, issue_id, REPO_KEY, "coding", "", status))
        db.commit()


def test_status_get_falls_back_to_pr_task_status_without_ledger():
    pr_num = 754321
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number LIKE ?",
                  (REPO_KEY, f"pr_{pr_num}%"))
        db.commit()
    _seed_task(f"#pr_{pr_num}_coding")
    r = client.get(f"/api/issues/pr_{pr_num}_coding/status", headers=_session_headers())
    assert r.status_code == 200, r.text[:400]
    out = r.json()
    assert out["status"] == "running"
    assert out["source"] == "fallback"
    assert out["fallback_reason"] == "issue_ledger_missing"
    assert out["status_source"] == "agent_tasks.status"
    assert out["id"] is None
    assert out["issue_number"] == f"pr_{pr_num}_coding"
    assert out["task_issue_id"] == f"pr_{pr_num}_coding"


def test_status_fallback_prefix_does_not_match_sibling_pr():
    pr_num = 754324
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number LIKE ?",
                  (REPO_KEY, f"pr_{pr_num}%"))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=? AND issue_id LIKE ?",
                  (REPO_KEY, f"#pr_{pr_num}%"))
        db.commit()
    _seed_task(f"#pr_{pr_num}23_coding", status="running")
    r = client.get(f"/api/issues/pr_{pr_num}/status", headers=_session_headers())
    assert r.status_code == 404, r.text[:400]


def test_status_fallback_prefers_requested_scene_over_newer_sibling():
    pr_num = 754325
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number LIKE ?",
                  (REPO_KEY, f"pr_{pr_num}%"))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=? AND issue_id LIKE ?",
                  (REPO_KEY, f"#pr_{pr_num}%"))
        db.commit()
    _seed_task(f"#pr_{pr_num}_coding", status="running",
               created_at="2026-01-01 00:00:00")
    _seed_task(f"#pr_{pr_num}_qa", status="completed",
               created_at="2026-02-01 00:00:00")
    r = client.get(f"/api/issues/pr_{pr_num}_coding/status", headers=_session_headers())
    assert r.status_code == 200, r.text[:400]
    out = r.json()
    assert out["status"] == "running"
    assert out["issue_number"] == f"pr_{pr_num}_coding"
    assert out["task_issue_id"] == f"pr_{pr_num}_coding"


def test_status_fallback_annotates_cross_scene_hit():
    pr_num = 754326
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number LIKE ?",
                  (REPO_KEY, f"pr_{pr_num}%"))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=? AND issue_id LIKE ?",
                  (REPO_KEY, f"#pr_{pr_num}%"))
        db.commit()
    _seed_task(f"#pr_{pr_num}_qa", status="running")
    r = client.get(f"/api/issues/pr_{pr_num}_coding/status", headers=_session_headers())
    assert r.status_code == 200, r.text[:400]
    out = r.json()
    assert out["issue_number"] == f"pr_{pr_num}_coding"
    assert out["task_issue_id"] == f"pr_{pr_num}_qa"


def test_status_get_numeric_card_id_is_not_treated_as_issue_number():
    card_id = 704810
    _seed_task(f"#{card_id}")
    r = client.get(f"/api/issues/{card_id}/status", headers=_session_headers())
    assert r.status_code == 404, r.text[:400]


def test_status_get_still_404_when_no_ledger_and_no_task():
    r = client.get("/api/issues/pr_704899/status", headers=_session_headers())
    assert r.status_code == 404, r.text[:400]


def test_fallback_pr_task_no_repo_key_returns_none():
    from src.domains.runtime.routes.issues import _fallback_pr_task
    pr_num = 754322
    _seed_task(f"#pr_{pr_num}_coding")
    assert _fallback_pr_task("", pr_num) == (None, None)


def test_fallback_pr_task_no_repo_key_skips_ambiguous_scan():
    from src.domains.runtime.routes.issues import _fallback_pr_task
    pr_num = 754323
    other = "gitcode:org/other754323"
    _seed_task(f"#pr_{pr_num}_coding")
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, prompt, status) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"t_{uuid.uuid4().hex}", "s", 1, 0, f"#pr_{pr_num}_other", other, "coding", "", "running"))
        db.commit()
    try:
        assert _fallback_pr_task("", pr_num) == (None, None)
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (other,))
            db.commit()
