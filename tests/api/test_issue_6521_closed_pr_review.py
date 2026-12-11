# -*- coding: utf-8 -*-
"""Issue #6521：Issue 已关闭但关联 PR 仍 open 时放行复核类交办。

覆盖 Spec 验收：
- closed Issue + 关联 PR open + 复核角色（qa）→ 自动放行，无需调用方另加后续语义标记；
- closed Issue + 关联 PR 已合并/关闭 → 仍拒绝，错误体带 PR 维度归因；
- 非复核角色（coding）不受本次放宽影响，closed Issue 仍然拒绝；
- 仅凭 pr_number（无 issue_number）可派发，不再触发 Issue 关闭门禁；
- 既有 issue_number 路径行为不变。
"""
from src.api import a2a_dispatch_idempotency as idem
from src.kernel.repo_key import A2A_ISSUE_CLOSED
from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

ISSUE_NUMBER = 5
PR = "901"
HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"


def _clean_issue():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO_KEY, ISSUE_NUMBER))
        c.execute("DELETE FROM grape_t_a2a_dispatch_fingerprint WHERE repo_key=?",
                  (REPO_KEY,))
        db.commit()


def _seed_closed_issue():
    _clean_issue()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, stage, completed_reason) VALUES (0, 'tester', ?, ?, 'closed', "
            "'completed', 'pending_review', 'issue_closed')",
            (REPO_KEY, ISSUE_NUMBER))
        db.commit()


class _FakePrClient:
    def __init__(self, pr):
        self._pr = pr

    def get_pr(self, _n):
        return self._pr


def _patch_pr(monkeypatch, pr):
    monkeypatch.setattr(
        "src.domains.runtime.issues_center._pr_vcs_client",
        lambda _repo_key: _FakePrClient(pr))


def _patch_live_head(monkeypatch, sha=HEAD):
    from src.domains.runtime.engine import repogit

    def _fake(repo_key, pr_number, attempts=1):
        return {"sha": sha, "ref": "feat/issue-5", "reason": ""}

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)


class TestPrStateNormalization:
    def test_open_is_reviewable(self):
        out = idem.check_associated_pr_reviewable(
            REPO_KEY, PR, pr_reader=lambda rk, n: {"state": "open"})
        assert out == {"reviewable": True, "state": "open", "reason": ""}, out

    def test_gitlab_opened_is_reviewable(self):
        out = idem.check_associated_pr_reviewable(
            REPO_KEY, PR, pr_reader=lambda rk, n: {"state": "opened"})
        assert out["reviewable"] is True and out["state"] == "open", out

    def test_merged_state_not_reviewable(self):
        out = idem.check_associated_pr_reviewable(
            REPO_KEY, PR, pr_reader=lambda rk, n: {"state": "merged"})
        assert out["reviewable"] is False and out["state"] == "merged", out

    def test_closed_with_merged_flag_not_reviewable(self):
        out = idem.check_associated_pr_reviewable(
            REPO_KEY, PR,
            pr_reader=lambda rk, n: {"state": "closed", "merged": True})
        assert out["reviewable"] is False and out["state"] == "merged", out

    def test_closed_not_reviewable(self):
        out = idem.check_associated_pr_reviewable(
            REPO_KEY, PR, pr_reader=lambda rk, n: {"state": "closed"})
        assert out["reviewable"] is False and out["state"] == "closed", out

    def test_unknown_state_not_reviewable(self):
        out = idem.check_associated_pr_reviewable(
            REPO_KEY, PR, pr_reader=lambda rk, n: {"state": "weird"})
        assert out["reviewable"] is False and out["state"] == "unknown", out

    def test_reader_error_fail_closed(self):
        def _boom(rk, n):
            raise RuntimeError("vcs down")
        out = idem.check_associated_pr_reviewable(REPO_KEY, PR, pr_reader=_boom)
        assert out["reviewable"] is False and out["state"] == "unknown", out
        assert out["reason"].startswith("pr_query_failed"), out

    def test_invalid_pr_not_reviewable(self):
        out = idem.check_associated_pr_reviewable(REPO_KEY, "abc")
        assert out["reviewable"] is False and out["reason"] == "invalid_pr_number", out


class TestClosedIssueReviewablePrHandoff(A2AGuardTestBase):
    def _body(self, agent="qa", with_pr=True, context="处理关联 PR 的改动"):
        payload = {
            "repository": "owner/repo",
            "account": "owner/repo",
            "issue_number": str(ISSUE_NUMBER),
            "context": context,
        }
        if with_pr:
            payload["pr_number"] = PR
        return {"agent": agent, "payload": payload}

    def setup_method(self, method):
        _clean_issue()

    def teardown_method(self):
        _clean_issue()
        super().teardown_method()

    def _patch_closed(self, monkeypatch):
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "closed")

    def test_qa_review_dispatched_when_pr_open(self, monkeypatch):
        self._patch_closed(monkeypatch)
        _patch_pr(monkeypatch, {"state": "open"})
        _patch_live_head(monkeypatch)
        _seed_closed_issue()
        client = self._setup()
        data = client.post("/api/a2a", json=self._body()).json()
        assert data.get("seq", 0) > 0, data
        assert data.get("handoff_result") == "ok", data
        assert len(self._events_for("qa")) == 1

    def test_qa_review_rejected_when_pr_merged(self, monkeypatch):
        self._patch_closed(monkeypatch)
        _patch_pr(monkeypatch, {"state": "closed", "merged": True})
        _seed_closed_issue()
        client = self._setup()
        data = client.post("/api/a2a", json=self._body()).json()
        assert data["skipped"] == "issue_closed", data
        assert data["error_code"] == A2A_ISSUE_CLOSED, data
        assert data["detail"].get("associated_pr_state") == "merged", data
        assert data["detail"].get("associated_pr_number") == PR, data
        assert data.get("detail", {}).get("alternatives"), data
        assert self._events_for("qa") == [], "PR 已合并不得放行复核"

    def test_coding_not_unblocked_by_open_pr(self, monkeypatch):
        self._patch_closed(monkeypatch)
        _patch_pr(monkeypatch, {"state": "open"})
        _seed_closed_issue()
        client = self._setup()
        data = client.post("/api/a2a", json=self._body(agent="coding")).json()
        assert data["skipped"] == "issue_closed", data
        assert self._events_for("coding") == [], "非复核角色不应被 PR 放宽"

    def test_qa_without_pr_still_rejected(self, monkeypatch):
        self._patch_closed(monkeypatch)
        _seed_closed_issue()
        client = self._setup()
        data = client.post("/api/a2a", json=self._body(with_pr=False)).json()
        assert data["skipped"] == "issue_closed", data
        assert self._events_for("qa") == [], "无法确认关联 PR 时不得放行"

    def test_pr_only_anchor_dispatches_with_closed_issue(self, monkeypatch):
        self._patch_closed(monkeypatch)
        _patch_pr(monkeypatch, {"state": "open"})
        _patch_live_head(monkeypatch)
        _seed_closed_issue()
        client = self._setup()
        body = {"agent": "qa", "payload": {
            "repository": "owner/repo", "account": "owner/repo",
            "pr_number": PR, "context": "处理关联 PR 的改动"}}
        resp = client.post("/api/a2a", json=body)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("seq", 0) > 0, data
        with db_lock:
            row = db.cursor().execute(
                "SELECT issue_id, entity_type FROM events WHERE seq=?",
                (data["seq"],)).fetchone()
        assert row[0] == f"#pr_{PR}", row
        assert row[1] == "pull_request", row


class TestIssueNumberPathRegression(A2AGuardTestBase):
    def setup_method(self, method):
        _clean_issue()

    def teardown_method(self):
        _clean_issue()
        super().teardown_method()

    def test_open_issue_issue_number_path_unchanged(self, monkeypatch):
        _patch_live_head(monkeypatch)
        # 平台 + VCS 均 open，关闭门禁不介入，既有 issue_number 路径照常派发。
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "open")
        client = self._setup()
        body = {"agent": "qa", "payload": {
            "repository": "owner/repo", "account": "owner/repo",
            "issue_number": str(ISSUE_NUMBER), "pr_number": PR,
            "context": "既有 issue_number 路径回归"}}
        data = client.post("/api/a2a", json=body).json()
        assert data.get("seq", 0) > 0, data
        assert len(self._events_for("qa")) == 1