"""Issue #7223：qa 审查不通过分支只登记 review_points（不决策）+ 结构化 403 留证。

覆盖权限矩阵：qa/coding/sre/issue × review-points（均可登记、不改 stage/state/owner）；
pending-review / review-pass / review-reject 仍仅节点 owner 可决策，越权返回
error_code=review_owner_mismatch 且无 issue 字段部分写入；登记/拒绝两条路径均落
review_point 事件并触发飞书通知。
"""
import os

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from unittest.mock import patch

import pytest

from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.runtime.routes import issues as issues_mod
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

REPO = "gitcode:org/test7223"
_uid = None


def _swallow(coro, *a, **k):
    try:
        coro.close()
    except Exception:
        pass
    return None


def _session_headers(agent_type="qa", repo_key=REPO):
    import uuid
    from src.kernel.auth_sdk import auth_token
    tok = auth_token.issue_session_token(
        session_key=f"rp-{uuid.uuid4().hex}", repo_key=repo_key, agent_type=agent_type,
        user_id=(_uid["id"] if _uid else 0))
    return {"Authorization": f"Bearer {tok}"}


def setup_module():
    global _uid
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='review_points_user'")
        db.commit()
    _uid = grape_account_db.create_grape_account(
        "review_points_user", email=None, password="".join(("pw", "123")))
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("review_points_user")


def teardown_module():
    if _uid:
        grape_account_db.soft_delete_account(_uid["id"])
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='review_points_user'")
        db.commit()


def _seed(status="processing", issue_number=7201, stage="qa", owner_agent="coding"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, issue_number))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent, review_points, review_refs) "
            "VALUES (?,?,?,?,?,?,?,?,?,'','')",
            (_uid["id"], "", REPO, issue_number, f"Issue #{issue_number}", "d",
             status, stage, owner_agent))
        db.commit()
        return c.lastrowid


def _row(issue_number=7201):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, stage, owner_agent, review_points, review_refs FROM issue "
            "WHERE repo_key=? AND issue_number=?", (REPO, issue_number)).fetchone()


def _events(issue_number=7201):
    with db_lock:
        return db.cursor().execute(
            "SELECT event_type, title, summary, payload FROM events "
            "WHERE repo_key=? AND issue_id=? ORDER BY seq DESC",
            (REPO, f"#{issue_number}")).fetchall()


@pytest.fixture()
def notify_spy(monkeypatch):
    calls = []
    import src.domains.runtime.im.notify as notify_mod

    def _spy(user_id, kind, text, **kw):
        calls.append({"user_id": user_id, "kind": kind, "text": text, **kw})
        return True

    monkeypatch.setattr(notify_mod, "enqueue_user_notify", _spy)
    return calls


class TestReviewPointsRegister:
    @pytest.mark.parametrize("agent", ["qa", "coding", "sre", "issue"])
    def test_participant_registers_without_state_change(self, agent, notify_spy):
        cid = _seed(issue_number=7201, owner_agent="coding")
        r = client.post(f"/api/issues/{cid}/review-points",
                        headers=_session_headers(agent_type=agent),
                        json={"review_points": f"[{agent}] Critical: 登录态未校验",
                              "references": "PR#7201"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ok"] is True and data["issue_id"] == cid
        assert data["status"] == "processing"
        assert data["review_point"]["references"] == "PR#7201"
        st = _row()
        assert st[0] == "processing" and st[1] == "qa" and st[2] == "coding"
        assert st[3] == f"[{agent}] Critical: 登录态未校验"
        assert st[4] == "PR#7201"
        assert notify_spy and notify_spy[-1]["card_fields"][0] == ("👤 登记人", agent)
        evs = _events()
        assert any(e[0] == "review_point" and "登记审核点质疑" in (e[2] or "") for e in evs)

    def test_detail_references_reads_back_summary_without_explicit_refs(self):
        cid = _seed(issue_number=7202)
        r = client.post(f"/api/issues/{cid}/review-points",
                        headers=_session_headers(agent_type="qa"),
                        json={"review_points": "Required: 缺少并发回归用例"})
        assert r.status_code == 200, r.text
        detail = issues_mod._review_point_readonly([REPO], "7202", issue_id=cid)
        assert detail == {"status": "", "references": "Required: 缺少并发回归用例"}

    def test_duplicate_content_is_idempotent(self, notify_spy):
        cid = _seed(issue_number=7203)
        body = {"review_points": "Critical: 鉴权缺失", "references": "PR#7203"}
        first = client.post(f"/api/issues/{cid}/review-points",
                            headers=_session_headers(), json=body)
        second = client.post(f"/api/issues/{cid}/review-points",
                             headers=_session_headers(), json=body)
        assert first.json()["changed"] is True
        assert second.json()["changed"] is False and second.json()["idempotent"] is True

    def test_register_refreshes_snapshot_when_already_pending_review(self, notify_spy):
        cid = _seed(status="pending_review", issue_number=7206)
        r = client.post(f"/api/issues/{cid}/review-points",
                        headers=_session_headers(agent_type="qa"),
                        json={"review_points": "Required: 快照需刷新",
                              "references": "PR#7206"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "pending_review" and data["changed"] is True
        st = _row(7206)
        assert st[0] == "pending_review" and st[3] == "Required: 快照需刷新"
        assert st[4] == "PR#7206"

    def test_non_participant_rejected_without_write(self, notify_spy):
        cid = _seed(issue_number=7204)
        r = client.post(f"/api/issues/{cid}/review-points",
                        headers=_session_headers(agent_type="vod"),
                        json={"review_points": "x"})
        assert r.status_code == 403
        assert r.json()["detail"]["error_code"] == "review_participant_required"
        st = _row(7204)
        assert st[3] == "" and st[4] == ""
        assert any(e[0] == "review_point" and "被拒" in (e[1] or "") for e in _events(7204))

    def test_non_review_stage_rejected(self):
        cid = _seed(stage="coding", issue_number=7207)
        r = client.post(f"/api/issues/{cid}/review-points",
                        headers=_session_headers(), json={"review_points": "x"})
        assert r.status_code == 409
        assert r.json()["detail"]["error_code"] == "review_point_not_open"
        st = _row(7207)
        assert st[3] == "" and st[4] == ""

    def test_terminal_issue_rejected(self):
        cid = _seed(status="completed", issue_number=7205)
        r = client.post(f"/api/issues/{cid}/review-points",
                        headers=_session_headers(), json={"review_points": "x"})
        assert r.status_code == 409
        assert r.json()["detail"]["error_code"] == "review_point_not_open"


class TestOwnerGateStructuredDenial:
    @pytest.mark.parametrize("agent,num", [("qa", 7211), ("sre", 7215), ("issue", 7216)])
    def test_pending_review_by_non_owner_is_structured_and_writes_nothing(self, agent, num, notify_spy):
        cid = _seed(issue_number=num, owner_agent="coding")
        r = client.post(f"/api/issues/{cid}/pending-review",
                        headers=_session_headers(agent_type=agent),
                        json={"review_points": "Critical: 参数未校验", "references": f"PR#{num}"})
        assert r.status_code == 403
        detail = r.json()["detail"]
        assert detail["error_code"] == "review_owner_mismatch"
        assert detail["owner"] == "coding"
        assert detail["agent_type"] == agent
        assert str(detail["issue_number"]) == str(num)
        assert detail["suggested_actions"]
        st = _row(num)
        assert st[0] == "processing" and st[1] == "qa" and st[2] == "coding"
        assert st[3] == "" and st[4] == ""
        evs = _events(num)
        assert any(e[0] == "review_point" and "被拒" in (e[1] or "") for e in evs)

    def test_owner_can_still_decide_pending_review(self, notify_spy):
        cid = _seed(issue_number=7212, owner_agent="coding")
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{cid}/pending-review",
                            headers=_session_headers(agent_type="coding"),
                            json={"review_points": "请确认"})
        assert r.status_code == 200 and r.json()["changed"] is True
        assert _row(7212)[0] == "pending_review"

    def test_review_pass_and_reject_remain_owner_only(self, notify_spy):
        for endpoint, body, num in (
                ("review-pass", {"target": "processing"}, 7213),
                ("review-reject", {"target": "processing"}, 7214)):
            cid = _seed(status="pending_review", issue_number=num, owner_agent="coding")
            denied = client.post(f"/api/issues/{cid}/{endpoint}",
                                 headers=_session_headers(agent_type="qa"), json=body)
            assert denied.status_code == 403
            assert denied.json()["detail"]["error_code"] == "review_owner_mismatch"
            ok = client.post(f"/api/issues/{cid}/{endpoint}",
                             headers=_session_headers(agent_type="coding"), json=body)
            assert ok.status_code == 200 and ok.json()["changed"] is True
