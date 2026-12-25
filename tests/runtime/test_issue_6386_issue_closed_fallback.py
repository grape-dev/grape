# -*- coding: utf-8 -*-
"""Issue #6386：a2a handoff 对已合入 PR 的已关闭 Issue 的回落。

覆盖已合入、未合入与提前误关，确保回落只对「真实已合入」生效：
- 已合入 PR 的 issue_closed → 200 pending_review 留证（不建任务、有持久留痕）；
- 未合入的 issue_closed → 保留拒绝语义（reopen 指引不丢失）；
- issue_closed_prematurely（PR 未合入即误关）→ 保留拒绝语义，不掩盖真实误关。
"""
from tests.runtime._a2a_guard_support import REPO_KEY, A2AGuardTestBase


def _clean_fallback_ledger(repo_key=REPO_KEY):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM event_skipped WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM events WHERE repo_key=?", (repo_key,))
        c.execute(
            "DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key=?", (repo_key,))
        db.commit()


class TestIssue6386ClosedIssueFallback(A2AGuardTestBase):
    def _body(self, agent="coding", context="PR 已合入后的修复项交办"):
        return {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "6386",
                "pr_number": "2764",
                "context": context,
            },
        }

    def setup_method(self, method):
        _clean_fallback_ledger()

    def _patch_closed(self, monkeypatch):
        import src.api.a2a_dispatch_idempotency as idi
        monkeypatch.setattr(idi, "check_issue_closed",
                            lambda rk, n: (True, "closed", "vcs"))

    def _seed_merged_pr(self):
        from src.domains.runtime.event_store import append_event
        append_event(
            REPO_KEY, "pull_request_merged", title="merge #2764",
            issue_id="#6386", source="gitcode", status="completed")

    def _register_pending_close(self):
        from src.domains.runtime import pr_issue_auto_close as pac
        pac.register_pending_close(REPO_KEY, 2764, [6386])

    def test_merged_pr_issue_closed_falls_back_to_pending_review(self, monkeypatch):
        self._patch_closed(monkeypatch)
        client = self._setup()
        self._seed_merged_pr()
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] == "pending_review", data
        assert data["handoff_result"] == "pending_review", data
        assert data["skipped"] == "issue_closed", data
        assert data["fallback"] == "pending_review", data
        assert data["ok"] is False
        # 回落语义的 message/error_message 不得复用拒绝（reopen）文案
        assert "pending-review" in data["message"], data["message"]
        assert "pending-review" in data["error_message"], data["error_message"]
        assert "请先重新打开" not in data["message"], data["message"]
        pending = (data.get("detail") or {}).get("pending_review") or {}
        assert pending.get("pr_number") == "2764", pending
        assert pending.get("issue_number") == 6386, pending
        assert self._events_for("coding", issue_id="#6386") == [], "fallback must not create task"
        skips = self._skips_for(issue_id="#6386")
        # 持久留证：除拒绝留痕外，另有 pending-review 回落码可追溯
        assert any(r[0] == "issue_closed_pending_review" for r in skips), skips
        assert any(r[0] == "issue_closed_pending_review" and "pr=2764" in (r[1] or "")
                   for r in skips), skips

    def test_unmerged_issue_closed_keeps_reject_semantics(self, monkeypatch):
        self._patch_closed(monkeypatch)
        # 无 pull_request_merged 证据 → 不得回落
        client = self._setup()
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] != "pending_review", data
        assert data["skipped"] == "issue_closed", data
        assert "请先重新打开" in (data.get("message") or ""), data
        assert self._events_for("coding", issue_id="#6386") == []
        skips = self._skips_for(issue_id="#6386")
        assert any(r[0] == "issue_closed" for r in skips), skips
        assert not any(r[0] == "issue_closed_pending_review" for r in skips), skips

    def test_premature_close_is_not_folded_into_pending_review(self, monkeypatch):
        self._patch_closed(monkeypatch)
        client = self._setup()
        self._register_pending_close()
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] != "pending_review", data
        assert data["skipped"] == "issue_closed_prematurely", data
        assert "reopen" in (data.get("hint") or ""), data
        assert self._events_for("coding", issue_id="#6386") == []
        skips = self._skips_for(issue_id="#6386")
        assert any(r[0] == "issue_closed_prematurely" for r in skips), skips
        assert not any(r[0] == "issue_closed_pending_review" for r in skips), skips
