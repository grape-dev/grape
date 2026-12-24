"""Issue #6197：PR 订阅场景伪 issue_id（`#pr_N_<uuid>`）置 pending-review 审核点。

背景（VOD 评论 207749696 / 207750396，反馈 id 15346）：PR 订阅派发任务的
`GRAPE_ISSUE_ID` 形如 `#pr_2338_<uuid>`，此前 `grape issues pending-review --issue_id`
只接受纯数字内部 id，伪 id 得到无说明 404，Medium 级发现项被迫降级为 PR 评论。

测试 seam（公开 HTTP 接口 `POST /api/issues/{issue_id}/pending-review`，伪 id 需
URL 编码为 `%23pr_...`）：

- 伪 id（含 UUID 形态 scene）→ 2xx，审核点落库、`review_status=pending_review`；
- 重复调用幂等（`changed=false`），内容变更再落库；
- 不存在的 PR 订阅 → 404 结构化错误，`detail.hint` 给出替代入口（PR 评论承载）；
- 畸形伪 id / 空 id → 400 `invalid issue_id`；
- 数字内部 id 既有链路不回归；
- 伪 id 分支与数字链路同口径鉴权（非 devops agent → 403）；
- 运行手册对该场景的限制与替代入口有明确说明。
"""
import os
import re
import uuid
from urllib.parse import quote

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

import pytest
from fastapi.testclient import TestClient
from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

RK = "gitcode:issue6197/grape"
PR_NUM = 2338
SCENE = "1c9f5a2e-0b7d-4e5a-9c3f-77aa10b0c9d4"          # 原反馈的 uuid 形态 scene
REF = f"#pr_{PR_NUM}_{SCENE}"
KEY = f"pr_{PR_NUM}_{SCENE}"
NUMERIC_NUMBER = 6197001

_uid = None


def _session_headers(repo_key=RK, agent_type="qa", session_key=None):
    from src.kernel.auth_sdk import auth_token
    tok = auth_token.issue_session_token(
        session_key=session_key or f"inv-{uuid.uuid4().hex}", repo_key=repo_key,
        agent_type=agent_type, user_id=(_uid["id"] if _uid else 0))
    return {"Authorization": f"Bearer {tok}"}


def _post(ref, headers=None, points="Medium 级不遵从：B2", refs="PR #2338 + 报告评论"):
    encoded = quote(ref, safe="")
    return client.post(
        f"/api/issues/{encoded}/pending-review",
        headers=headers or _session_headers(),
        json={"review_points": points, "references": refs})


def _seed_pr_task(session_key="pr-6197-task", ticket=REF):
    """#3593/#6339：PR 维度仅允许 PR 订阅任务 token 调用——给会话种一张
    agent_tasks 票据（issue_id=pr_ 伪票据），使 `_require_pr_review_scope` 放行。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, agent_session_id, runtime_id, "
            "issue_id, repo_key, agent_type, prompt) VALUES (?,?,?,?,?,?,?)",
            (session_key, "sess-6197", 1, ticket, RK, "qa", "pr6197"))
        db.commit()
    return session_key


def _seed_pr_event(issue_id=REF, title="PR 订阅审查任务"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id LIKE '#pr_%'", (RK,))
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, status) "
            "VALUES (?,?,?,?,?,?)",
            (RK, issue_id, "a2a_event", "qa", title, "completed"))
        db.commit()


def _cleanup_pr_card():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number LIKE 'pr_%'", (RK,))
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id LIKE '#pr_%'", (RK,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=? AND issue_id LIKE '#pr_%'", (RK,))
        db.commit()


def _carrier_row():
    with db_lock:
        return db.cursor().execute(
            "SELECT id, status, stage, review_points, review_refs FROM issue "
            "WHERE repo_key=? AND issue_number=?", (RK, KEY)).fetchone()


def setup_module():
    global _uid
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='issue6197_user'")
        db.commit()
    _uid = grape_account_db.create_grape_account("issue6197_user", email=None, password="pw123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("issue6197_user")
    user_db.mark_user_repo_join(_uid["id"], RK, True, True)


def teardown_module():
    _cleanup_pr_card()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, NUMERIC_NUMBER))
        db.commit()
    if _uid:
        grape_account_db.soft_delete_account(_uid["id"])
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='issue6197_user'")
        db.commit()


@pytest.fixture(autouse=True)
def _clean_pr_state():
    _cleanup_pr_card()
    yield
    _cleanup_pr_card()


# ---------- 伪 id 置位成功（原反馈 404 复现路径）----------

def test_pr_subscription_pseudo_id_sets_pending_review():
    _seed_pr_event()
    r = _post(REF, headers=_session_headers(session_key=_seed_pr_task()))
    assert r.status_code == 200, f"{r.request.url} -> {r.status_code} {r.text[:400]}"
    out = r.json()
    assert out["ok"] is True
    assert out["changed"] is True
    assert out["status"] == "pending_review"
    assert out["review_status"] == "pending_review"
    row = _carrier_row()
    assert row is not None
    assert row[1] == "pending_review"
    assert row[3] == "Medium 级不遵从：B2"
    assert row[4] == "PR #2338 + 报告评论"


def test_pr_subscription_pseudo_id_repeat_idempotent_and_update():
    _seed_pr_event()
    _h = _session_headers(session_key=_seed_pr_task())
    assert _post(REF, headers=_h).json()["changed"] is True
    assert _post(REF, headers=_h).json()["changed"] is False
    assert _post(REF, headers=_h, points="Medium 级不遵从：B2+B4",
                 refs="PR #2338 + 评论 v2").json()["changed"] is True
    row = _carrier_row()
    assert row[3] == "Medium 级不遵从：B2+B4"
    assert row[4] == "PR #2338 + 评论 v2"


def test_pr_subscription_pseudo_id_readback_same_source():
    """置位后 status get 按同一 `issue.status` 读回 pending_review。"""
    _seed_pr_event()
    _hdr = _session_headers(session_key=_seed_pr_task())
    _post(REF, headers=_hdr)
    r = client.get(f"/api/issues/{quote(REF, safe='')}/status", headers=_hdr)
    assert r.status_code == 200, r.text[:400]
    out = r.json()
    assert out["status"] == "pending_review"
    assert out["review_status"] == "pending_review"


# ---------- 无法唯一映射：结构化错误 + 替代入口 ----------

def test_unknown_pr_subscription_returns_structured_404_with_alternative():
    r = _post(f"#pr_{PR_NUM}_missing-scene")
    assert r.status_code == 404, f"{r.status_code} {r.text[:400]}"
    detail = r.json().get("detail") or {}
    assert detail.get("code") == 404
    # #6197 判定仍在最前（防伪 id 造卡），但 404 响应体统一为 #3593 降级契约：
    # reason=pr_subscription_not_found + pr_ticket_ids + fallback（两侧语义并存）。
    assert detail.get("reason") == "pr_subscription_not_found"
    assert detail.get("pr_ticket_ids") == []
    assert detail.get("fallback", {}).get("channel") == "pr_comment"
    assert "PR 票据不存在" in detail.get("message", "")
    assert "pr_subscription_not_found" in detail.get("hint", ""), \
        "404 须保留 #6197 的存在性判定语义（pr_subscription_not_found）"
    assert "pulls comments create" in detail.get("hint", ""), \
        "404 须给出可执行的替代入口（PR 评论承载）"


# ---------- 非法 id / 数字 id 不回归 ----------

def test_malformed_and_empty_pseudo_returns_400_invalid_issue_id():
    # 路径分隔符 `/` 的形态由路由层处理（不在单段 id 语义内），解析级反例见
    # tests/runtime/test_issue_5246_pr_pseudo_pending_review.py。
    for bad in ("", "#pr_", "#pr_abc_x", "#pr_0_scene", "#pr_12_"):
        r = _post(bad)
        assert r.status_code == 400, f"{bad!r} -> {r.status_code} {r.text[:300]}"
        detail = r.json().get("detail") or {}
        assert detail.get("message") == "invalid issue_id", (bad, detail)


def test_numeric_issue_id_behavior_unchanged():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, NUMERIC_NUMBER))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage) VALUES (?,?,?,?,?,?,?,?)",
            (1, "realuser", RK, NUMERIC_NUMBER, "数字链路回归", "desc", "processing", "qa"))
        db.commit()
        card_id = c.lastrowid
    r = client.post(f"/api/issues/{card_id}/pending-review",
                    headers=_session_headers(),
                    json={"review_points": "数字审核点", "references": "PR#6197"})
    assert r.status_code == 200, f"{r.status_code} {r.text[:400]}"
    out = r.json()
    assert out["issue_id"] == card_id
    assert out["changed"] is True
    assert out["status"] == "pending_review"


# ---------- 鉴权同口径（防伪 id 绕过非 devops 白名单）----------

def test_non_devops_agent_cannot_set_pr_pseudo_review():
    _seed_pr_event()
    r = _post(REF, headers=_session_headers(agent_type="chat"))
    assert r.status_code == 403, f"{r.status_code} {r.text[:400]}"
    assert _carrier_row() is None, "403 分支不得落库审核点载体"


# ---------- 运行手册：限制与替代入口 ----------

_RUNBOOKS = (
    ".grape/skills/qa/ai-coding-review/grape-architecture-guardian-v3/"
    "references/architecture-guardian-3-runbook.md",
    ".grape/skills/qa/ai-coding-review/grape-architecture-guardian/"
    "references/architecture-review-runbook.md",
)


def test_runbooks_document_pr_pseudo_pending_review():
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for rel in _RUNBOOKS:
        text = open(os.path.join(root, rel), encoding="utf-8").read()
        assert "#pr_" in text and "pending-review" in text, f"{rel} 未说明伪 id 置审核点"
        assert re.search(r"PR 无关联 Issue|PR 订阅", text), f"{rel} 未标注 PR 订阅场景"
        assert "pulls comments create" in text or "PR 评论" in text, \
            f"{rel} 未给出不支持时的替代入口（PR 评论承载）"