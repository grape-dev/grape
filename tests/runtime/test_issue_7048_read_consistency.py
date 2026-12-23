"""Issue #7048 读侧一致性契约回归：事件标题映射、关闭单 title/body、状态回退。

只覆盖本次真正改动的读路径，已由 #5204/#533/#3608 锁定的 pulls head 回源、
scenes --repo 过滤与 PR 评论漏返不在此重复。
"""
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


# ---------- 事件标题单一映射（AC-6） ----------

def test_a2a_event_title_falls_back_to_type_mapping():
    assert resolve_event_title("a2a_event", "") == "A2A 派发"


def test_a2a_event_rejects_failure_receipt_title():
    wrong = "流水线节点执行失败，请及时跟进。\n\nIssue：#1"
    assert resolve_event_title("a2a_event", wrong) == "A2A 派发"


def test_runtime_blocked_keeps_failure_receipt_title():
    receipt = "流水线节点执行失败，请及时跟进。"
    assert resolve_event_title("runtime_blocked", receipt) == receipt


# ---------- pulls head 未同步标记（AC-1，补充 not_resynced/回源提示） ----------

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


# ---------- 关闭单 title/body 从台账投影（AC-3） ----------

def test_closed_issue_detail_has_title_and_body():
    _seed_issue(704801, "关闭单标题", "关闭单正文", status="completed")
    r = client.get(f"/api/issues/{OWNER}/{REPO}/704801", headers=_session_headers())
    assert r.status_code == 200, r.text[:400]
    out = r.json()
    assert out["title"] == "关闭单标题"
    assert out["body"] == "关闭单正文"
    assert out["task_description"] == "关闭单正文"


# ---------- 缺台账回退当前任务态（AC-4） ----------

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
    # PR 订阅任务真实落库键带 scene（`#pr_<num>_<scene>`），按 PR 号前缀命中。
    r = client.get(f"/api/issues/pr_{pr_num}_coding/status", headers=_session_headers())
    assert r.status_code == 200, r.text[:400]
    out = r.json()
    assert out["status"] == "running"
    assert out["source"] == "fallback"
    assert out["fallback_reason"] == "issue_ledger_missing"
    assert out["status_source"] == "agent_tasks.status"
    # 回退不伪造内部主键，issue_number 保持伪 id 键而非把它当 Issue 编号。
    assert out["id"] is None
    assert out["issue_number"] == f"pr_{pr_num}_coding"
    # 实际命中的任务键与请求键一致（精确命中，未跨 scene）。
    assert out["task_issue_id"] == f"pr_{pr_num}_coding"


def test_status_fallback_prefix_does_not_match_sibling_pr():
    # SQL LIKE 的 `_` 是单字符通配：未锚定时 `#pr_754324_%` 会命中
    # `#pr_75432423_coding`（`_` 吃掉 '2'、`%` 吃掉 '3_coding'），把兄弟 PR 的
    # 任务态当成该 PR 返回。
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
    # 同一 PR 多个 scene 各有任务行时，请求 scene 的精确键优先，不被更晚写入的
    # 兄弟 scene 任务态顶替。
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
    # 请求 scene 无任务行、仅有该 PR 其它 scene 时，按 PR 号前缀回退，并用
    # task_issue_id 标注实际命中的任务键，响应 issue_number 仍回显请求键。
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
    # 数字入参是内部卡片主键；缺台账时不得顺手当 Issue 编号回退，
    # 否则内部 id 恰等于同仓某 Issue 编号时会返回另一个 Issue 的状态。
    card_id = 704810
    _seed_task(f"#{card_id}")
    r = client.get(f"/api/issues/{card_id}/status", headers=_session_headers())
    assert r.status_code == 404, r.text[:400]


def test_status_get_still_404_when_no_ledger_and_no_task():
    r = client.get("/api/issues/pr_704899/status", headers=_session_headers())
    assert r.status_code == 404, r.text[:400]


def test_fallback_pr_task_no_repo_key_returns_none():
    # CS4-15：JWT / API Key 无 repo_key 时不做跨仓库反查（避免全表扫描），
    # 直接返回 (None, None) 交由调用方 404。
    from src.domains.runtime.routes.issues import _fallback_pr_task
    pr_num = 754322
    _seed_task(f"#pr_{pr_num}_coding")
    assert _fallback_pr_task("", pr_num) == (None, None)


def test_fallback_pr_task_no_repo_key_skips_ambiguous_scan():
    # CS4-15：无 repo_key 时不再扫描 agent_tasks 判歧义，直接返回 (None, None)。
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
