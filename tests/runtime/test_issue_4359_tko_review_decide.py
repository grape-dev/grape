"""Issue #4359：任务级接管 token（tko_）承接 review_decide 能力。

覆盖验收面（Spec: 方案 A，最小权限）：
1. tko_ 对本 issue 调 review-pass → 平台 review 状态真实变化（pending_review → processing）；
2. tko_ 对本 issue 调 review-reject → 真实变化（pending_review → awaiting_input）；
3. 越权：跨 issue / 跨仓库 → 403，状态不变；
4. 越权：target=done（终态）→ 403（人工专属闸保持；tk_ 仍是既有 400 口径）；
5. 越权：接管会话已结束（finished）→ 403；
6. 重复调用幂等（changed=false，无状态跳变、不报错）；
7. 每次决策写审计：谁 / 何时 / 哪个 issue / pass|reject / 真实变更；
8. tk_ 原路径不变（review-pass/reject 语义、done 400）；
9. tko_ 不能扩用到 pending-review（能力只落在 review 决策两端点）；
10. tko_ 调 confirm-done / awaiting-input → 403（人工闸与 agent_self 能力位不扩权）；
11. tko_ review-reject target=processing 打回；
12. 审计写失败不回滚已落状态，只告警（状态与响应仍按真实变更返回）。
"""
import json
import os

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.db_setup import init_database                     # noqa: E402
from src.api.deps import get_current_user_or_api_key           # noqa: E402
from src.api.main import app                                   # noqa: E402
from src.kernel.session_manager import db, db_lock             # noqa: E402

_REPO = "gitcode:org/tko4359"
_OTHER_REPO = "gitcode:org/tko4359-other"
_NUM = 4359
_OTHER_NUM = 4399

client = TestClient(app)


def _nofollow(coro, *a, **k):
    try:
        coro.close()
    except Exception:
        pass
    return None


def _takeover_user(session_key="takeover:t_4359_a", repo_key=_REPO, agent_type="qa", uid="7"):
    return {"id": uid, "username": "taker", "auth_type": "takeover",
            "token": "tko_x", "token_type": "takeover", "kind": "takeover",
            "repo_key": repo_key, "agent_type": agent_type, "session_key": session_key}


def _session_user(repo_key=_REPO, agent_type="qa"):
    return {"id": "7", "username": "", "auth_type": "session_token",
            "token": "tk_x", "token_type": "session_token",
            "repo_key": repo_key, "agent_type": agent_type, "session_key": "t_4359_worker"}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    """鉴权注入 + 通知旁路（本用例只关心状态机/鉴权/审计）。"""
    init_database()
    monkeypatch.setattr("src.domains.runtime.issues_center.maybe_notify_review_point_status",
                        lambda *a, **k: None, raising=False)
    monkeypatch.setattr("src.domains.runtime.issues_center._fire_notify_coro",
                        _nofollow, raising=False)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key IN (?, ?)", (_REPO, _OTHER_REPO))
        c.execute("DELETE FROM takeover_sessions WHERE repo_key IN (?, ?)", (_REPO, _OTHER_REPO))
        db.commit()
    yield
    app.dependency_overrides.clear()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key IN (?, ?)", (_REPO, _OTHER_REPO))
        c.execute("DELETE FROM takeover_sessions WHERE repo_key IN (?, ?)", (_REPO, _OTHER_REPO))
        db.commit()


def _set_user(user):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: user


def _seed_issue(status="pending_review", repo=_REPO, number=_NUM, owner="qa"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (repo, number))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, owner_agent) VALUES (0, '', ?, ?, ?, ?, ?, ?)",
            (repo, number, "tko review 决策", "d", status, owner))
        card_id = c.lastrowid
        db.commit()
    return card_id


def _seed_takeover(session_id="t_4359_a", repo=_REPO, number=_NUM, status="active", agent="qa"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM takeover_sessions WHERE id=?", (session_id,))
        c.execute(
            "INSERT INTO takeover_sessions (id, active_key, task_id, event_seq, repo_key, "
            "issue_id, agent_type, user_id, username, status, token_sha256, "
            "token_expires_at, token_issued_at) VALUES (?,?,?,0,?,?,?,?,?,?,'x',0,1)",
            (f"tkos_{session_id}", session_id, session_id, repo, f"#{number}", agent, "7",
             "taker", status))
        db.commit()


def _status(card_id):
    with db_lock:
        row = db.cursor().execute("SELECT status FROM issue WHERE id=?", (card_id,)).fetchone()
    return (row[0] if row else "") or ""


def _audit_mark():
    """本次决策前的审计水位（audit_logs 是跨用例累积的哈希链，只断言新增行）。"""
    with db_lock:
        row = db.cursor().execute("SELECT COALESCE(MAX(seq), 0) FROM audit_logs").fetchone()
    return int(row[0] or 0)


def _audit_rows(since=0, number=_NUM, repo=_REPO):
    with db_lock:
        rows = db.cursor().execute(
            "SELECT detail, created_at FROM audit_logs "
            "WHERE event_type='issue_review_decided' AND seq > ? ORDER BY seq", (since,)).fetchall()
    out = []
    for detail, created_at in rows:
        try:
            d = json.loads(detail or "{}")
        except Exception:
            continue
        if d.get("issue_number") == number and d.get("repo_key") == repo:
            out.append((d, created_at))
    return out


# ───────── 1/2. 正向：本 issue 真实落状态 + 审计 ─────────

def test_takeover_review_pass_changes_status_and_audits():
    cid = _seed_issue()
    _seed_takeover()
    _set_user(_takeover_user())
    mark = _audit_mark()

    r = client.post(f"/api/issues/{cid}/review-pass",
                    json={"target": "processing", "evidence": "本地 qa 复核通过"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["changed"] is True
    assert body["result"] == "passed_processing"
    assert body["status"] == "processing"
    assert _status(cid) == "processing"

    rows = _audit_rows(mark)
    assert len(rows) == 1
    detail, created_at = rows[0]
    assert detail["decision"] == "pass"
    assert detail["target"] == "processing"
    assert detail["auth_type"] == "takeover"
    assert detail["repo_key"] == _REPO
    assert detail["issue_number"] == _NUM
    assert detail["changed"] is True
    assert detail["task_id"] == "t_4359_a"
    assert detail["username"] == "taker"
    assert created_at  # 何时


def test_coding_takeover_review_pass_is_not_gated_by_agent_name():
    """场景可无 QA：coding 接管是当前节点 owner 时，review-pass 按原语义执行。"""
    cid = _seed_issue(owner="coding")
    _seed_takeover(agent="coding")
    _set_user(_takeover_user(agent_type="coding"))
    r = client.post(f"/api/issues/{cid}/review-pass", json={"target": "processing"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["changed"] is True, body
    assert body["status"] == "processing"
    assert _status(cid) == "processing"


def test_review_pass_rejects_after_finish_requested():
    """S-4：finish 申请后 tko_ 只读，review 决策也冻结。"""
    cid = _seed_issue(owner="qa")
    _seed_takeover(agent="qa")
    _set_user(_takeover_user(agent_type="qa"))
    import time as _t
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE takeover_sessions SET finish_requested_at=? WHERE task_id=?",
                  (int(_t.time()), "t_4359_a"))
        db.commit()
    r = client.post(f"/api/issues/{cid}/review-pass", json={"target": "processing"})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "takeover_finish_pending_read_only"
    assert _status(cid) == "pending_review"


def test_review_pass_rejects_wrong_scene_owner():
    """有 QA 节点的场景：coding 接管不能代替 QA 做 review 决策。"""
    cid = _seed_issue(owner="qa")
    _seed_takeover(agent="coding")
    _set_user(_takeover_user(agent_type="coding"))
    r = client.post(f"/api/issues/{cid}/review-pass", json={"target": "processing"})
    assert r.status_code == 403, r.text
    assert "owner=qa" in r.json()["detail"]["message"]
    assert _status(cid) == "pending_review"


def test_session_token_review_pass_rejects_wrong_scene_owner():
    """tk_ 同样受场景 owner 约束，避免 coding 会话绕过 QA。"""
    cid = _seed_issue(owner="qa")
    _set_user(_session_user(agent_type="coding"))
    r = client.post(f"/api/issues/{cid}/review-pass", json={"target": "processing"})
    assert r.status_code == 403, r.text
    assert "owner=qa" in r.json()["detail"]["message"]
    assert _status(cid) == "pending_review"


def test_takeover_review_reject_changes_status_and_audits():
    cid = _seed_issue()
    _seed_takeover()
    _set_user(_takeover_user())
    mark = _audit_mark()

    r = client.post(f"/api/issues/{cid}/review-reject",
                    json={"target": "awaiting_input", "reason": "需要补充验收证据"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["changed"] is True
    assert body["result"] == "rejected_awaiting_input"
    assert body["status"] == "awaiting_input"
    assert _status(cid) == "awaiting_input"

    rows = _audit_rows(mark)
    assert len(rows) == 1
    assert rows[0][0]["decision"] == "reject"


# ───────── 3. 越权：跨 issue / 跨仓库 ─────────

def test_takeover_cross_issue_forbidden():
    cid = _seed_issue()                      # 本 issue = #4359
    _seed_takeover(number=_OTHER_NUM)        # 接管会话绑定 #4399
    _set_user(_takeover_user())
    mark = _audit_mark()

    r = client.post(f"/api/issues/{cid}/review-pass", json={"target": "processing"})

    assert r.status_code == 403
    assert "仅限本 issue" in r.json()["detail"]["message"]
    assert _status(cid) == "pending_review"
    assert _audit_rows(mark) == []


def test_takeover_cross_repo_forbidden():
    cid = _seed_issue()
    _seed_takeover(repo=_OTHER_REPO)
    _set_user(_takeover_user(repo_key=_OTHER_REPO))

    r = client.post(f"/api/issues/{cid}/review-reject", json={"target": "processing"})

    assert r.status_code == 403
    assert "作用域" in r.json()["detail"]["message"]
    assert _status(cid) == "pending_review"


# ───────── 4. 越权：done（人工专属） ─────────

def test_takeover_done_forbidden_403():
    cid = _seed_issue()
    _seed_takeover()
    _set_user(_takeover_user())

    r = client.post(f"/api/issues/{cid}/review-pass", json={"target": "done"})

    assert r.status_code == 403
    assert r.json()["detail"]["reason"] == "agent_finalize_forbidden"
    assert _status(cid) == "pending_review"


def test_session_token_done_still_400():
    """tk_ 原口径不变：agent 终态通道仍是 400 + agent_finalize_forbidden。"""
    cid = _seed_issue()
    _set_user(_session_user())

    r = client.post(f"/api/issues/{cid}/review-pass", json={"target": "done"})

    assert r.status_code == 400
    assert r.json()["detail"]["reason"] == "agent_finalize_forbidden"
    assert _status(cid) == "pending_review"


# ───────── 5. 越权：接管会话已结束 ─────────

def test_takeover_finished_session_forbidden():
    cid = _seed_issue()
    _seed_takeover(status="finished")
    _set_user(_takeover_user())

    r = client.post(f"/api/issues/{cid}/review-pass", json={"target": "processing"})

    assert r.status_code == 403
    assert "接管会话已结束" in r.json()["detail"]["message"]
    assert _status(cid) == "pending_review"


def test_takeover_user_without_session_key_forbidden():
    cid = _seed_issue()
    _seed_takeover()
    _set_user(_takeover_user(session_key=""))

    r = client.post(f"/api/issues/{cid}/review-pass", json={"target": "processing"})

    assert r.status_code == 403
    assert _status(cid) == "pending_review"


# ───────── 6. 幂等 ─────────

def test_takeover_repeat_pass_idempotent():
    cid = _seed_issue()
    _seed_takeover()
    _set_user(_takeover_user())
    mark = _audit_mark()

    first = client.post(f"/api/issues/{cid}/review-pass", json={"target": "processing"})
    second = client.post(f"/api/issues/{cid}/review-pass", json={"target": "processing"})

    assert first.status_code == 200 and first.json()["changed"] is True
    assert second.status_code == 200
    body = second.json()
    assert body["changed"] is False
    assert body["result"] == "noop" and body["reason"] == "already_target"
    assert body["status"] == "processing"
    assert _status(cid) == "processing"
    # 两次决策都留痕，幂等那次标记 changed=false
    assert [r[0]["changed"] for r in _audit_rows(mark)] == [True, False]


# ───────── 7. tk_ 原路径不变 ─────────

def test_session_token_review_pass_still_works():
    cid = _seed_issue()
    _set_user(_session_user())

    r = client.post(f"/api/issues/{cid}/review-pass",
                    json={"target": "processing", "evidence": "worker qa 通过"})

    assert r.status_code == 200
    assert r.json()["changed"] is True
    assert _status(cid) == "processing"


# ───────── 8. 能力只放开 review 两端点 ─────────

def test_takeover_cannot_call_pending_review():
    cid = _seed_issue(status="processing")
    _seed_takeover()
    _set_user(_takeover_user())

    r = client.post(f"/api/issues/{cid}/pending-review", json={"review_points": "x"})

    assert r.status_code == 403
    assert _status(cid) == "processing"


@pytest.mark.parametrize("auth_type", ["api_key", "jwt"])
def test_user_level_credentials_forbidden(auth_type):
    cid = _seed_issue()
    _set_user({"id": "7", "username": "u", "auth_type": auth_type, "token": "x"})

    r = client.post(f"/api/issues/{cid}/review-pass", json={"target": "processing"})

    assert r.status_code == 403
    assert _status(cid) == "pending_review"


def test_takeover_agent_outside_devops_forbidden():
    cid = _seed_issue()
    _seed_takeover(agent="chat")
    _set_user(_takeover_user(agent_type="chat"))

    r = client.post(f"/api/issues/{cid}/review-pass", json={"target": "processing"})

    assert r.status_code == 403
    assert _status(cid) == "pending_review"


# ───────── 9. 补测（QA 复审）：人工闸 / agent_self 端点对 tko_ 的边界 ─────────

def test_takeover_confirm_done_forbidden_403():
    """confirm-done 是人专属（user_scope），接管 token 无该能力位 → 403 且状态不变。"""
    cid = _seed_issue()
    _seed_takeover()
    _set_user(_takeover_user())

    r = client.post(f"/api/issues/{cid}/confirm-done", json={"confirmation": "本地 qa 代为确认"})

    assert r.status_code == 403
    assert "Session token not allowed" in r.json()["detail"]["message"]
    assert _status(cid) == "pending_review"


def test_takeover_awaiting_input_forbidden():
    """awaiting-input 属 agent_self（仅 tk_），接管 token → 403 且状态不变。"""
    cid = _seed_issue(status="processing")
    _seed_takeover()
    _set_user(_takeover_user())

    r = client.post(f"/api/issues/{cid}/awaiting-input", json={"questions": "需要澄清"})

    assert r.status_code == 403
    assert _status(cid) == "processing"


def test_takeover_reject_target_processing_pushes_back():
    """打回默认路径：pending_review → processing，审计记录 target=processing。"""
    cid = _seed_issue()
    _seed_takeover()
    _set_user(_takeover_user())
    mark = _audit_mark()

    r = client.post(f"/api/issues/{cid}/review-reject",
                    json={"target": "processing", "reason": "缺验收证据，打回继续改"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["changed"] is True
    assert body["result"] == "rejected_processing"
    assert body["status"] == "processing"
    assert _status(cid) == "processing"
    rows = _audit_rows(mark)
    assert len(rows) == 1 and rows[0][0]["target"] == "processing"


def test_takeover_audit_failure_keeps_status_and_only_warns(monkeypatch):
    """审计写抛异常：状态照常落地、响应仍 200，只落一条告警（不回滚、不 500）。"""
    cid = _seed_issue()
    _seed_takeover()
    _set_user(_takeover_user())
    warnings = []

    import src.domains.mgmt.public as mgmt_public

    def _boom(*_a, **_k):
        raise RuntimeError("audit chain broken")

    monkeypatch.setattr(mgmt_public, "log_audit", _boom)
    monkeypatch.setattr("src.domains.runtime.routes.issues.log.warning",
                        lambda msg, *a, **k: warnings.append(str(msg)))

    r = client.post(f"/api/issues/{cid}/review-pass", json={"target": "processing"})

    assert r.status_code == 200, r.text
    assert r.json()["changed"] is True
    assert _status(cid) == "processing"
    assert any("review-decide" in w and "audit failed" in w for w in warnings)