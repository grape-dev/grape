# -*- coding: utf-8 -*-
"""Issue #6550：issues list 默认过滤合成订阅卡，显式 include_synthetic 返回并标记。

覆盖：
1. 默认（include_synthetic=0）不含 is_synthetic=true 行，total 与过滤后集合一致。
2. include_synthetic=1 返回合成行，字段 is_synthetic/synthetic_kind 完整、编号为空可识别。
3. issue_number 为 0/空的 assignee 订阅卡均按 assignee_subscription 识别。
4. PR 订阅伪卡片（is_pr_event）不是合成卡，默认口径下保留。
5. 分页路径 SQL 过滤生效，total/has_more 与过滤后集合一致。
"""
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:issue6550-owner/repo"


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "issue", "event_active_guard",
                  "managed_repos", "devops_agent_session"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (_REPO,))
            except Exception:
                pass
        db.commit()


def _mk_row(issue_number, status="active", title="t"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) "
            "VALUES ('u1', 'tester', ?, ?, ?, '', ?, 'coding', 'coding')",
            (_REPO, issue_number, title, status))
        db.commit()


class TestIncludeSyntheticMocked:
    def _patch(self, monkeypatch, items, pr_items=None):
        import src.domains.runtime.issues_center as ic
        import src.domains.runtime.routes.issues as ri
        import src.domains.mgmt.user.org_db as orgdb
        monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [_REPO])
        monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {})
        monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None: {})
        monkeypatch.setattr(ri, "_issue_attachments_batch", lambda ks, *a, **k: {})
        monkeypatch.setattr(ri, "_query_pr_subscription_events", lambda ks, *a, **k: list(pr_items or []))
        monkeypatch.setattr(ic, "_query_tasks", lambda where, params, order_by,
                            include_user_id=False, limit=None, offset=None: list(items))
        monkeypatch.setattr(ic, "_build_assignee_filter", lambda a, clauses, params: None)
        monkeypatch.setattr(ic, "_build_creator_filter", lambda a, clauses, params: None)
        monkeypatch.setattr(orgdb, "is_org_personal", lambda org_id: True)

    def _call(self, include_synthetic):
        import src.domains.runtime.routes.issues as ri
        return ri.list_repo_issues(
            "own", "repo", status="", sort_order="desc", mode="time",
            assignees="", creators="", q="", statuses="", scene_id="",
            page=1, per_page=0, recent_terminal=0, include_deleted=0,
            include_synthetic=include_synthetic, user={"id": 1, "org_id": 0})

    def test_default_excludes_synthetic(self, monkeypatch):
        # 默认过滤在 SQL WHERE 完成（见 TestIncludeSyntheticDb 的分页 total 一致性用例），
        # 路由层不再二次过滤，故 _query_tasks 只会返回 SQL 过滤后的真实行。
        items = [
            {"id": 11, "repo_key": _REPO, "issue_number": 85, "status": "active",
             "created_at": "2026-12-10 00:00:00"},
        ]
        self._patch(monkeypatch, items)
        out = self._call(include_synthetic=0)
        assert [it["issue_number"] for it in out["issues"]] == [85]
        assert out["total"] == 1
        assert out["issues"][0]["is_synthetic"] is False

    def test_include_synthetic_returns_marked_row(self, monkeypatch):
        items = [
            {"id": 11, "repo_key": _REPO, "issue_number": 85, "status": "active",
             "created_at": "2026-12-10 00:00:00"},
            {"id": 12, "repo_key": _REPO, "issue_number": 0, "status": "active",
             "created_at": "2026-12-10 00:01:00"},
        ]
        self._patch(monkeypatch, items)
        out = self._call(include_synthetic=1)
        synth = [it for it in out["issues"] if it["is_synthetic"]]
        assert len(synth) == 1
        row = synth[0]
        assert not row["issue_number"]
        assert row["synthetic_kind"] == "assignee_subscription"
        assert out["total"] == 2

    def test_empty_issue_number_is_synthetic(self, monkeypatch):
        items = [
            {"id": 12, "repo_key": _REPO, "issue_number": "", "status": "active",
             "created_at": "2026-12-10 00:01:00"},
        ]
        self._patch(monkeypatch, items)
        out = self._call(include_synthetic=1)
        assert len(out["issues"]) == 1
        row = out["issues"][0]
        assert row["is_synthetic"] is True
        assert row["synthetic_kind"] == "assignee_subscription"
        assert not row["issue_number"]

    def test_pr_subscription_card_not_filtered(self, monkeypatch):
        items = [{"id": 11, "repo_key": _REPO, "issue_number": 90, "status": "active",
                  "created_at": "2026-12-10 00:00:00"}]
        pr_card = {"id": -85, "issue_number": 85, "title": "PR #85", "status": "running",
                   "created_at": "2026-12-10 00:02:00", "repo_key": _REPO,
                   "is_pr_event": True, "pr_seq": 5, "qa_history": [], "events_count": 1,
                   "latest_event": None, "assignee": "u"}
        self._patch(monkeypatch, items, pr_items=[pr_card])
        out = self._call(include_synthetic=0)
        pr_rows = [it for it in out["issues"] if it.get("is_pr_event")]
        assert len(pr_rows) == 1
        assert pr_rows[0]["is_synthetic"] is False


class TestIncludeSyntheticDb:
    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        yield
        _clean()

    def _call(self, include_synthetic):
        import src.domains.runtime.routes.issues as ri
        return ri.list_repo_issues(
            "issue6550-owner", "repo", status="", sort_order="desc", mode="time",
            assignees="", creators="", q="", statuses="", scene_id="",
            page=1, per_page=50, recent_terminal=None, include_deleted=0,
            include_synthetic=include_synthetic, user={"id": 1, "org_id": 0})

    def test_paged_filter_and_total_consistent(self, monkeypatch):
        import src.domains.runtime.routes.issues as ri
        monkeypatch.setattr(ri, "_query_pr_subscription_events", lambda ks, *a, **k: [])
        _mk_row(101, title="real-101")
        _mk_row(102, title="real-102")
        _mk_row(0, title="synthetic-zero")
        _mk_row("", title="synthetic-empty")
        out = self._call(include_synthetic=0)
        nums = {str(it.get("issue_number")) for it in out["issues"]}
        assert nums == {"101", "102"}
        assert out["total"] == 2
        assert out["has_more"] is False
        assert all(it["is_synthetic"] is False for it in out["issues"])

        out2 = self._call(include_synthetic=1)
        synth = [it for it in out2["issues"] if it["is_synthetic"]]
        assert len(synth) == 2
        assert all(it["synthetic_kind"] == "assignee_subscription" for it in synth)
        assert out2["total"] == 4