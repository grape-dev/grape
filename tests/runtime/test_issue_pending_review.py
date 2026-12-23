"""issues pending-review（待审核·Agent 显式阶段审核点）测试（issue-pending-review-explicit-design.md）。

任意 devops agent（vod/issue/coding/qa/sre）经会话 tk_ 显式：pending-review（进入待审核，不改 stage）、
review-pass（判定通过→processing/done）、review-reject（判定未通过→processing/awaiting_input）。
与 awaiting-input 对称（等用户双态）。
"""
import os
import sys
import asyncio
import json
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient
from src.api.main import app
from src.domains.runtime.routes import issues as issues_mod
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

_uid = None
_BOT_TOKEN = "bot_review_test_token"
# unified_user_mapping.user_id 是 INTEGER PRIMARY KEY（rowid 别名），无法承载 UUID 账号主键；
# 飞书身份列按 D105 口径挂在一个非零整数哨兵行上，issue/token 侧仍用真实 UUID 账号 id。
_MAPPING_UID = 999901


def _swallow(coro, *a, **k):
    try:
        coro.close()
    except Exception:
        pass
    return None


def _session_headers(repo_key="gitcode:org/test", agent_type="qa"):
    import uuid
    from src.kernel.auth_sdk import auth_token
    tok = auth_token.issue_session_token(
        session_key=f"rev-{uuid.uuid4().hex}", repo_key=repo_key, agent_type=agent_type,
        user_id=(_uid["id"] if _uid else 0))
    return {"Authorization": f"Bearer {tok}"}


def setup_module():
    global _uid
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='review_user'")
        c.execute("DELETE FROM unified_user_mapping WHERE gitcode_user='review_eric'")
        db.commit()
    _uid = grape_account_db.create_grape_account("review_user", email=None, password="pw123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("review_user")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO unified_user_mapping (user_id, gitcode_user, feishu_open_id, feishu_name, updated_at) "
                  "VALUES (?,?,?,?,datetime('now'))", (_MAPPING_UID, "review_eric", "ou_review", "Eric"))
        c.execute("INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, webhook_id, bot_gitcode_token) "
                  "VALUES ('gitcode:org/test','org','test','org/test',1,?)", (_BOT_TOKEN,))
        db.commit()
    user_db.mark_user_repo_join(_uid["id"], "gitcode:org/test", True, True)


def teardown_module():
    if _uid:
        grape_account_db.soft_delete_account(_uid["id"])
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='review_user'")
        c.execute("DELETE FROM unified_user_mapping WHERE gitcode_user='review_eric'")
        db.commit()


def _seed(status="processing", issue_number=21, assignee="review_eric", stage="vod",
          owner_agent="vod"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key='gitcode:org/test' AND issue_number=?", (issue_number,))
        c.execute("DELETE FROM chat_conversations WHERE repo_key='gitcode:org/test' AND title=?", (f"Issue #{issue_number}",))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description, status, stage, owner_agent) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (_uid["id"], assignee, "gitcode:org/test", issue_number, "待审核需求", "d", status, stage, owner_agent))
        card_id = c.lastrowid
        db.commit()
        return card_id


def _status(issue_number=21):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, stage FROM issue WHERE repo_key='gitcode:org/test' AND issue_number=?",
            (issue_number,)).fetchone()


def _review_row(issue_number):
    with db_lock:
        return db.cursor().execute(
            "SELECT review_points, review_pass_record FROM issue "
            "WHERE repo_key='gitcode:org/test' AND issue_number=?",
            (issue_number,)).fetchone()


class TestPendingReview:
    def test_qa_sets_pending_review(self):
        cid = _seed()
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{cid}/pending-review",
                            headers=_session_headers(agent_type="qa"),
                            json={"review_points": "请确认是否合入该 PR（#11 变更）", "references": "PR#11"})
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True and data["issue_id"] == cid
        assert data["status"] == "pending_review" and data["changed"] is True
        st = _status()
        assert st[0] == "pending_review"
        assert st[1] == "vod"  # 不改 stage（seed 默认 stage 由 issue 建档为 vod/processing）

    def test_any_devops_agent_allowed(self):
        for agent in ("vod", "issue", "coding", "sre"):
            cid = _seed(issue_number=21 if agent != "sre" else 22)
            with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
                r = client.post(f"/api/issues/{cid}/pending-review",
                                headers=_session_headers(agent_type=agent),
                                json={"review_points": "审核点"})
            assert r.status_code == 200 and r.json()["changed"] is True

    def test_review_points_written_to_conversation(self):
        from src.domains.runtime.issues_center import _run_pending_review_notify
        from src.kernel.session_manager import get_messages
        cid = _seed(issue_number=23)
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{cid}/pending-review",
                            headers=_session_headers(agent_type="qa"),
                            json={"review_points": "请确认是否合并", "references": "PR#23"})
        assert r.status_code == 200 and r.json()["changed"] is True
        with db_lock:
            conv = db.cursor().execute(
                "SELECT conversation_id FROM issue WHERE id=?", (cid,)).fetchone()
        assert conv and conv[0]
        asyncio.run(_run_pending_review_notify(None, None, _uid["id"], conv[0], "",
                                               "请确认是否合并", "PR#23",
                                               "gitcode:org/test", 23, {}))
        msgs = get_messages(conv[0], limit=30)
        assert any("请确认是否合并" in (m.get("content") or "") for m in msgs)

    def test_non_devops_agent_403(self):
        cid = _seed()
        r = client.post(f"/api/issues/{cid}/pending-review",
                        headers=_session_headers(agent_type="chat"), json={"review_points": "x"})
        assert r.status_code == 403
        detail = r.json()["detail"]
        assert detail["error_code"] == "agent_not_devops"
        assert detail["next_step"]

    def test_repo_mismatch_403(self):
        cid = _seed()
        r = client.post(f"/api/issues/{cid}/pending-review",
                        headers=_session_headers(repo_key="gitcode:org/other", agent_type="qa"),
                        json={"review_points": "x"})
        assert r.status_code == 403
        detail = r.json()["detail"]
        assert detail["error_code"] == "repo_scope_mismatch"
        assert detail["next_step"]

    def test_owner_mismatch_403_is_diagnosable(self):
        """Issue #7056：非当前审核节点 owner 的 qa 调用返回带 error_code 与 next_step 的 403。"""
        cid = _seed(owner_agent="coding")
        r = client.post(f"/api/issues/{cid}/pending-review",
                        headers=_session_headers(agent_type="qa"), json={"review_points": "x"})
        assert r.status_code == 403
        detail = r.json()["detail"]
        assert detail["error_code"] == "review_owner_mismatch"
        assert detail["next_step"]
        assert detail["expected_agent"] == "coding"

    def test_non_session_403(self):
        cid = _seed()
        r = client.post(f"/api/issues/{cid}/pending-review",
                        headers={"Authorization": f"Bearer {_BOT_TOKEN}"}, json={"review_points": "x"})
        assert r.status_code in (401, 403)

    def test_terminal_or_duplicate_changed_false(self):
        for st in ("completed", "cancelled"):
            cid = _seed(status=st)
            r = client.post(f"/api/issues/{cid}/pending-review",
                            headers=_session_headers(agent_type="qa"), json={"review_points": "x"})
            assert r.status_code == 200
            assert r.json()["changed"] is False

    def test_duplicate_pending_review_idempotent_200(self):
        """Issue #725：已是 pending_review 且内容相同 → 200 幂等短路（idempotent:true，无副作用）。"""
        cid = _seed(status="pending_review", issue_number=25)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE issue SET review_points=?, review_refs=? WHERE id=?",
                      ("再次提交", "", cid))
            db.commit()
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow) as _ct:
            r = client.post(f"/api/issues/{cid}/pending-review",
                            headers=_session_headers(agent_type="qa"),
                            json={"review_points": "再次提交", "references": ""})
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True and data["status"] == "pending_review"
        assert data["changed"] is False and data["idempotent"] is True
        # 幂等短路：不写会话审核点（conversation_id 保持为空）、不调度通知
        with db_lock:
            conv = db.cursor().execute("SELECT conversation_id FROM issue WHERE id=?", (cid,)).fetchone()
        assert conv and not conv[0]
        _ct.assert_not_called()
        assert _status(issue_number=25)[0] == "pending_review"

    def test_pending_review_content_change_refreshes_snapshot(self):
        """Issue #6361：已在位但内容变化时在位刷新快照，changed=true 且详情可回读。"""
        cid = _seed(status="pending_review", issue_number=28)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE issue SET review_points=?, review_refs=? WHERE id=?",
                      ("旧审核点", "PR#1", cid))
            db.commit()
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{cid}/pending-review",
                            headers=_session_headers(agent_type="qa"),
                            json={"review_points": "新审核点", "references": "PR#1"})
        data = r.json()
        assert data["changed"] is True and data["idempotent"] is False
        assert "updated" not in data and "reason" not in data
        with db_lock:
            row = db.cursor().execute(
                "SELECT review_points, review_refs FROM issue WHERE id=?", (cid,)).fetchone()
        assert row == ("新审核点", "PR#1")

        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{cid}/pending-review",
                            headers=_session_headers(agent_type="qa"),
                            json={"review_points": "新审核点", "references": "PR#1"})
        assert r.json()["changed"] is False and r.json()["idempotent"] is True

    def test_terminal_idempotent_flag(self):
        """Issue #725：completed/cancelled 终态短路同样携带 idempotent:true。"""
        for st in ("completed", "cancelled"):
            cid = _seed(status=st, issue_number=26)
            r = client.post(f"/api/issues/{cid}/pending-review",
                            headers=_session_headers(agent_type="qa"), json={"review_points": "x"})
            assert r.status_code == 200
            data = r.json()
            assert data["changed"] is False and data["idempotent"] is True
            assert data["status"] == st

    def test_first_call_unaffected_no_idempotent_flag(self):
        """首次调用（processing → pending_review）行为不变：changed=true 且无 idempotent 短路标识。"""
        cid = _seed(status="processing", issue_number=27)
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{cid}/pending-review",
                            headers=_session_headers(agent_type="qa"), json={"review_points": "首次"})
        assert r.status_code == 200
        data = r.json()
        assert data["changed"] is True and data["idempotent"] is False
        assert _status(issue_number=27)[0] == "pending_review"

    def test_card_id_collision_resolves_primary_row(self):
        """Issue #725：内部卡片 id 与同仓 issue_number 撞号时，主键命中优先于 #672 number 兜底。

        构造：行 A（number=71，processing，内部主键 R）；行 B（number=R，completed）。
        以 issue_id=R 调用 → 主键命中行 A（作用域匹配）为权威（changed=true），
        若 number 兜底错误抢占则解析到行 B（completed → idempotent=true 短路）。
        """
        cid = _seed(status="processing", issue_number=71)          # 行 A：内部主键 R
        _seed(status="completed", issue_number=cid)                # 行 B：number 撞 R
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{cid}/pending-review",
                            headers=_session_headers(agent_type="qa"),
                            json={"review_points": "撞号场景"})
        assert r.status_code == 200
        data = r.json()
        assert data["issue_id"] == cid
        assert data["changed"] is True and data["idempotent"] is False
        assert data["status"] == "pending_review"
        assert _status(issue_number=71)[0] == "pending_review"     # 行 A 被迁移
        assert _status(issue_number=cid)[0] == "completed"         # 行 B 不受影响

    def test_review_pass_processing(self):
        cid = _seed(status="pending_review")
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"), json={"target": "processing", "evidence": "用户确认 ok"})
        assert r.status_code == 200
        assert _status()[0] == "processing"

    def test_review_pass_done(self):
        cid = _seed(status="pending_review")
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"), json={"target": "done"})
        assert r.status_code == 200
        st = _status()
        assert st[0] == "completed"
        assert st[1] == "done"

    def test_review_reject_to_awaiting_input(self):
        cid = _seed(status="pending_review")
        r = client.post(f"/api/issues/{cid}/review-reject",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "awaiting_input", "reason": "需求仍未明确"})
        assert r.status_code == 200
        assert _status()[0] == "awaiting_input"

    def test_review_reject_to_processing(self):
        cid = _seed(status="pending_review")
        r = client.post(f"/api/issues/{cid}/review-reject",
                        headers=_session_headers(agent_type="qa"), json={"target": "processing"})
        assert r.status_code == 200
        assert _status()[0] == "processing"

    def test_review_action_when_not_pending_persists_pass(self):
        cid = _seed(status="processing")
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"), json={"target": "processing"})
        d = r.json()
        assert d["changed"] is True and d["result"] == "passed_processing"
        assert _status()[0] == "processing"

    def test_feishu_open_id_by_user_id(self):
        # user_id 定位优先（assignee='' 时仍可触达）；_get_feishu_open_id('') 为空证明兜底必要
        from src.domains.runtime.issues_center import _get_feishu_open_id, _get_feishu_open_id_by_user_id
        assert _get_feishu_open_id_by_user_id(_MAPPING_UID) == "ou_review"
        assert _get_feishu_open_id("") == ""

    def test_pending_review_with_empty_assignee_ok(self):
        # assignee 为空仍能设待审核（通知 open_id 走 user_id 定位）；不崩溃、状态正确
        cid = _seed(issue_number=24, assignee="")
        with patch.object(issues_mod.asyncio, "create_task", side_effect=_swallow):
            r = client.post(f"/api/issues/{cid}/pending-review",
                            headers=_session_headers(agent_type="qa"),
                            json={"review_points": "请确认", "references": ""})
        assert r.status_code == 200
        assert r.json()["changed"] is True
        assert _status(issue_number=24)[0] == "pending_review"


class TestReviewPassLastNodeNormalize:
    """review-pass-last-node-force-done-design.md：末节点触达时 target=processing → 归一 done。"""

    def test_last_node_processing_normalized_to_done(self):
        # 默认场景末节点 sre（next=done）+ status=pending_review
        cid = _seed(status="pending_review", issue_number=31, stage="sre")
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="sre"),
                        json={"target": "processing", "evidence": "用户确认 ok"})
        assert r.status_code == 200
        data = r.json()
        assert data["result"] == "passed_done"
        assert data["status"] == "completed"
        st = _status(issue_number=31)
        assert st[0] == "completed"
        assert st[1] == "done"

    def test_middle_node_processing_not_normalized(self):
        # 中继节点 qa（next=sre，非末节点）→ 保持 processing
        cid = _seed(status="pending_review", issue_number=32, stage="qa")
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing"})
        assert r.status_code == 200
        data = r.json()
        assert data["result"] == "passed_processing"
        assert data["status"] == "processing"
        st = _status(issue_number=32)
        assert st[0] == "processing"
        assert st[1] == "qa"  # stage 不变

    def test_explicit_done_unaffected(self):
        cid = _seed(status="pending_review", issue_number=33, stage="sre")
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="sre"),
                        json={"target": "done"})
        assert r.status_code == 200
        assert r.json()["result"] == "passed_done"

    def test_last_node_active_target_done_force_completed(self):
        """#2266 复诊：末节点 + status=active（CLI 从未进入 pending_review）+ target=done → 放行 done。"""
        cid = _seed(status="active", issue_number=34, stage="sre")
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="sre"),
                        json={"target": "done", "evidence": "用户确认合入 PR #N"})
        assert r.status_code == 200
        data = r.json()
        assert data["result"] == "passed_done"
        assert data["status"] == "completed"
        st = _status(issue_number=34)
        assert st[0] == "completed"
        assert st[1] == "done"

    def test_middle_node_active_target_done_noop(self):
        """守卫：中继节点（qa，next=sre）status=active + target=done → noop（防中间节点误终态）。"""
        cid = _seed(status="active", issue_number=35, stage="qa")
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "done"})
        assert r.status_code == 200
        data = r.json()
        assert data["result"] == "noop"
        st = _status(issue_number=35)
        assert st[0] == "active"

    def test_is_last_stage_node_helper(self):
        from src.domains.runtime.issues_center import _is_last_stage_node
        _seed(status="processing", issue_number=41, stage="sre")
        assert _is_last_stage_node("gitcode:org/test", 41) is True
        _seed(status="processing", issue_number=42, stage="qa")
        assert _is_last_stage_node("gitcode:org/test", 42) is False
        _seed(status="processing", issue_number=43, stage="done")
        assert _is_last_stage_node("gitcode:org/test", 43) is False  # 终态 → 保守 False
        _seed(status="processing", issue_number=44, stage="")
        assert _is_last_stage_node("gitcode:org/test", 44) is False  # 未知 → 保守 False

class TestReviewActionContract:
    """Issue #1599：review-reject/review-pass 三态返回体（命中/幂等/前置态不符）+ 真实 status 回读。"""

    def test_reject_hit_returns_real_status_and_changed(self):
        cid = _seed(status="pending_review", issue_number=51)
        r = client.post(f"/api/issues/{cid}/review-reject",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing", "reason": "驳回"})
        assert r.status_code == 200
        d = r.json()
        assert d["changed"] is True
        assert d["status"] == "processing"
        assert d["result"] == "rejected_processing"
        assert d["reason"] == ""
        assert _status(issue_number=51)[0] == "processing"

    def test_reject_hit_awaiting_input(self):
        cid = _seed(status="pending_review", issue_number=52)
        r = client.post(f"/api/issues/{cid}/review-reject",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "awaiting_input", "reason": "需求不明确"})
        assert r.status_code == 200
        d = r.json()
        assert d["changed"] is True
        assert d["status"] == "awaiting_input"
        assert d["result"] == "rejected_awaiting_input"
        assert _status(issue_number=52)[0] == "awaiting_input"

    def test_pass_hit_processing(self):
        cid = _seed(status="pending_review", issue_number=53, stage="qa")
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing"})
        assert r.status_code == 200
        d = r.json()
        assert d["changed"] is True
        assert d["status"] == "processing"
        assert d["result"] == "passed_processing"
        assert _status(issue_number=53)[0] == "processing"

    def test_pass_hit_done(self):
        cid = _seed(status="pending_review", issue_number=54)
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "done"})
        assert r.status_code == 200
        d = r.json()
        assert d["changed"] is True
        assert d["status"] == "completed"
        assert d["result"] == "passed_done"
        st = _status(issue_number=54)
        assert st[0] == "completed" and st[1] == "done"

    def test_reject_idempotent_already_target(self):
        cid = _seed(status="processing", issue_number=55)
        r = client.post(f"/api/issues/{cid}/review-reject",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing"})
        assert r.status_code == 200
        d = r.json()
        assert d["changed"] is False
        assert d["status"] == "processing"
        assert d["result"] == "noop" and d["reason"] == "already_target"
        assert _status(issue_number=55)[0] == "processing"

    def test_pass_idempotent_already_persisted(self):
        cid = _seed(status="processing", issue_number=56, stage="qa")
        first = client.post(f"/api/issues/{cid}/review-pass",
                            headers=_session_headers(agent_type="qa"),
                            json={"target": "processing", "round": 1, "head_sha": "1" * 40})
        assert first.json()["changed"] is True
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing", "round": 1, "head_sha": "1" * 40})
        assert r.status_code == 200
        d = r.json()
        assert d["changed"] is False
        assert d["status"] == "processing"
        assert d["result"] == "noop" and d["reason"] == "already_persisted"
        assert d["noop_code"] == "already_persisted"

    def test_pass_already_completed_target_done_idempotent(self):
        cid = _seed(status="completed", issue_number=57)
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "done"})
        assert r.status_code == 200
        d = r.json()
        assert d["changed"] is False
        assert d["status"] == "completed"
        assert d["reason"] == "already_target"

    def test_reject_precondition_mismatch_awaiting_input(self):
        cid = _seed(status="awaiting_input", issue_number=58)
        r = client.post(f"/api/issues/{cid}/review-reject",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing"})
        assert r.status_code == 200
        d = r.json()
        assert d["changed"] is False
        assert d["status"] == "awaiting_input"
        assert d["result"] == "noop" and d["reason"] == "not_pending_review"
        assert d["status"] != "pending_review"  # 回归 #11218：禁止伪成功回显
        assert _status(issue_number=58)[0] == "awaiting_input"

    def test_reject_precondition_mismatch_active(self):
        cid = _seed(status="active", issue_number=59)
        r = client.post(f"/api/issues/{cid}/review-reject",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing"})
        assert r.status_code == 200
        d = r.json()
        assert d["changed"] is False
        assert d["status"] == "active"
        assert d["reason"] == "not_pending_review"

    def test_reject_terminal_completed(self):
        cid = _seed(status="completed", issue_number=60)
        r = client.post(f"/api/issues/{cid}/review-reject",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing"})
        assert r.status_code == 200
        d = r.json()
        assert d["changed"] is False
        assert d["status"] == "completed"
        assert d["result"] == "noop" and d["reason"] == "terminal"

    def test_pass_terminal_completed_target_processing(self):
        cid = _seed(status="completed", issue_number=61)
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing"})
        assert r.status_code == 200
        d = r.json()
        assert d["changed"] is False
        assert d["status"] == "completed"
        assert d["reason"] == "terminal"


class TestReviewPassPersistence:
    """Issue #7074：processing 态 review-pass 落可回读 pass 记录并在 detail 回读。"""

    def test_processing_pass_persists_and_detail_reads_back(self):
        cid = _seed(status="processing", issue_number=81, stage="qa")
        head = "a" * 40
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing", "evidence": "用户确认通过",
                              "round": 2, "head_sha": head})
        assert r.status_code == 200
        d = r.json()
        assert d["changed"] is True and d["result"] == "passed_processing"
        assert d["status"] == "processing" and d["noop_code"] == ""
        points, raw = _review_row(81)
        assert points == "用户确认通过"
        rec = json.loads(raw)
        assert rec["round"] == 2 and rec["head"] == head
        assert rec["evidence"] == "用户确认通过" and rec["at"]
        detail = client.get("/api/issues/org/test/81",
                            headers=_session_headers(agent_type="qa")).json()
        rp = detail["review_point"]
        assert rp["status"] == "processing"
        assert rp["round"] == 2 and rp["head"] == head
        assert rp["evidence"] == "用户确认通过" and rp["recorded_at"]

    def test_repeat_same_round_and_head_is_already_persisted(self):
        cid = _seed(status="processing", issue_number=82, stage="qa")
        body = {"target": "processing", "evidence": "通过", "round": 3,
                "head_sha": "b" * 40}
        first = client.post(f"/api/issues/{cid}/review-pass",
                            headers=_session_headers(agent_type="qa"), json=body)
        assert first.json()["changed"] is True
        points, raw = _review_row(82)
        second = client.post(f"/api/issues/{cid}/review-pass",
                             headers=_session_headers(agent_type="qa"), json=body)
        d = second.json()
        assert d["changed"] is False and d["result"] == "noop"
        assert d["reason"] == "already_persisted"
        assert d["noop_code"] == "already_persisted"
        assert _status(issue_number=82)[0] == "processing"
        assert _review_row(82) == (points, raw)

    def test_new_round_writes_new_pass_record(self):
        cid = _seed(status="processing", issue_number=83, stage="qa")
        client.post(f"/api/issues/{cid}/review-pass",
                    headers=_session_headers(agent_type="qa"),
                    json={"target": "processing", "round": 1, "head_sha": "c" * 40})
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing", "evidence": "第二轮通过",
                              "round": 4, "head_sha": "d" * 40})
        assert r.json()["changed"] is True
        rec = json.loads(_review_row(83)[1])
        assert rec["round"] == 4 and rec["head"] == "d" * 40
        assert rec["evidence"] == "第二轮通过"

    def test_explicit_waiver_registers_pass(self):
        cid = _seed(status="processing", issue_number=84, stage="qa")
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing", "waiver": "qa/review.json 已登记",
                              "round": 1, "head_sha": "e" * 40})
        assert r.json()["changed"] is True
        points, raw = _review_row(84)
        assert points == "qa/review.json 已登记"
        assert json.loads(raw)["waiver"] == "qa/review.json 已登记"

    def test_terminal_state_not_persisted_and_marked_state_not_allowed(self):
        cid = _seed(status="completed", issue_number=85, stage="qa")
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="qa"),
                        json={"target": "processing"})
        d = r.json()
        assert d["changed"] is False and d["reason"] == "terminal"
        assert d["noop_code"] == "state_not_allowed"
        assert _review_row(85)[1] == ""

    def test_last_node_already_pending_review_persists_record(self):
        cid = _seed(status="pending_review", issue_number=86, stage="sre")
        r = client.post(f"/api/issues/{cid}/review-pass",
                        headers=_session_headers(agent_type="sre"),
                        json={"target": "processing", "evidence": "末节点通过",
                              "round": 5, "head_sha": "f" * 40})
        assert r.status_code == 200
        assert r.json()["result"] == "pending_review"
        assert _status(issue_number=86)[0] == "pending_review"
        rec = json.loads(_review_row(86)[1])
        assert rec["status"] == "pending_review" and rec["round"] == 5
        detail = client.get("/api/issues/org/test/86",
                            headers=_session_headers(agent_type="sre")).json()
        assert detail["review_point"]["status"] == "pending_review"
        assert detail["review_point"]["round"] == 5

    def test_reject_after_pass_record_reads_authoritative_processing_status(self):
        # review-reject 不清 review_pass_record，快照 status 仍是 pending_review；
        # 投影必须取权威行 status=processing，不得让快照冒充在位审核点（#4063）。
        cid = _seed(status="pending_review", issue_number=87, stage="sre")
        client.post(f"/api/issues/{cid}/review-pass",
                    headers=_session_headers(agent_type="sre"),
                    json={"target": "processing", "evidence": "通过",
                          "round": 2, "head_sha": "9" * 40})
        assert json.loads(_review_row(87)[1])["status"] == "pending_review"
        r = client.post(f"/api/issues/{cid}/review-reject",
                        headers=_session_headers(agent_type="sre"),
                        json={"target": "processing", "reason": "需补充"})
        assert r.status_code == 200 and r.json()["status"] == "processing"
        detail = client.get("/api/issues/org/test/87",
                            headers=_session_headers(agent_type="sre")).json()
        assert detail["task_status"] == "processing"
        assert detail["review_point"]["status"] == "processing"

    def test_status_get_degrades_when_review_pass_record_column_missing(self):
        import sqlite3
        cid = _seed(status="processing", issue_number=88, stage="qa")

        class _CursorProxy:
            def __init__(self, real):
                self._real = real

            def execute(self, sql, params=()):
                if "review_pass_record" in sql:
                    raise sqlite3.OperationalError("no such column: review_pass_record")
                return self._real.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self._real, name)

        class _DbProxy:
            def __init__(self, real):
                self._real = real

            def cursor(self):
                return _CursorProxy(self._real.cursor())

            def __getattr__(self, name):
                return getattr(self._real, name)

        with patch.object(issues_mod, "_rt_db", _DbProxy(issues_mod._rt_db)):
            r = client.get(f"/api/issues/{cid}/status",
                           headers=_session_headers(agent_type="qa"))
        assert r.status_code == 200
        assert r.json()["issue_number"] == 88
        assert r.json()["status"] == "processing"


class TestReviewStateDriftConvergence:
    """Issue #1599：审核态单一事实源（issue.status 为准）+ 两条漂移链路收敛。"""

    def test_derive_review_status_uses_task_status_only(self):
        from src.domains.runtime.pipeline_status import derive_review_status
        assert derive_review_status("pending_review", "processing") == "in_progress"
        assert derive_review_status("pending_review", "") == "in_progress"
        assert derive_review_status("pending_review", "awaiting_input") == "awaiting_input"
        assert derive_review_status("qa", "pending_review") == "pending_review"

    def test_resume_rolls_back_stage_to_owner(self):
        from src.domains.runtime.issues_center import _resume_issue_waiting
        _seed(status="pending_review", issue_number=71, stage="pending_review", owner_agent="qa")
        assert _resume_issue_waiting("gitcode:org/test", 71) is True
        st = _status(issue_number=71)
        assert st[0] == "processing"
        assert st[1] == "qa"

    def test_resume_sentinel_owner_falls_back_to_issue(self):
        from src.domains.runtime.issues_center import _resume_issue_waiting
        _seed(status="pending_review", issue_number=72, stage="pending_review", owner_agent="bot_takeover")
        assert _resume_issue_waiting("gitcode:org/test", 72) is True
        st = _status(issue_number=72)
        assert st[0] == "processing"
        assert st[1] == "issue"

    def test_resume_awaiting_input_keeps_real_stage(self):
        from src.domains.runtime.issues_center import _resume_issue_waiting
        _seed(status="awaiting_input", issue_number=73, stage="issue", owner_agent="issue")
        assert _resume_issue_waiting("gitcode:org/test", 73) is True
        st = _status(issue_number=73)
        assert st[0] == "processing"
        assert st[1] == "issue"

    def test_set_issue_stage_clears_stale_pending_review(self):
        from src.api.session_store import set_issue_stage
        _seed(status="pending_review", issue_number=74, stage="pending_review", owner_agent="qa")
        set_issue_stage("gitcode:org/test", "#74", "qa", "qa")
        st = _status(issue_number=74)
        assert st[0] == "processing"
        assert st[1] == "qa"

    def test_set_issue_stage_keeps_terminal_status(self):
        from src.api.session_store import set_issue_stage
        _seed(status="completed", issue_number=75, stage="qa", owner_agent="qa")
        set_issue_stage("gitcode:org/test", "#75", "sre", "sre")
        assert _status(issue_number=75)[0] == "completed"

    def test_no_ghost_review_after_resume(self):
        from src.domains.runtime.issues_center import _resume_issue_waiting
        from src.domains.runtime.pipeline_status import derive_review_status
        _seed(status="pending_review", issue_number=76, stage="pending_review", owner_agent="qa")
        assert _resume_issue_waiting("gitcode:org/test", 76) is True
        st = _status(issue_number=76)
        assert derive_review_status(st[1], st[0]) == "in_progress"
