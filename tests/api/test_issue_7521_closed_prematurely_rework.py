# -*- coding: utf-8 -*-
"""Issue #7521：提前关闭 Issue + 关联 PR 仍 open 时放行返工派发。

覆盖 Spec 验收：
- closed-prematurely Issue + 关联 PR open + coding → 派发成功并落 bypass 审计；
- head 已推进（compared != live）→ 仍放行，响应标 reanchor_head=true；
- 关联 PR merged / closed / 无法确认 → 仍拒绝，错误体带 PR 归因、recovery_action
  与 alternatives；
- qa 复核路径（#6521）不变；
- 无关联 PR 时维持 issue_closed_prematurely 拒绝；
- 派发后 Issue 保持 closed，不回流阶段。
"""
from src.api import a2a_dispatch_idempotency as idem
from src.kernel.repo_key import A2A_ISSUE_CLOSED
from src.kernel.session_manager import db, db_lock
from src.domains.runtime import pr_issue_auto_close

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

ISSUE_NUMBER = 5
PR = "902"
LIVE_HEAD = "abcdef1234567890abcdef1234567890abcdef12"
ANCHOR_HEAD = "1234567890abcdef1234567890abcdef12345678"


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
            "'completed', 'pending_review', 'issue_closed_prematurely')",
            (REPO_KEY, ISSUE_NUMBER))
        db.commit()


def _patch_premature(monkeypatch):
    monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "closed")
    monkeypatch.setattr(pr_issue_auto_close, "has_pending_close_for_issue",
                        lambda *a, **_k: True)
    # Mock SHA authority to provide valid target_base_sha (bypass base SHA gate)
    from src.domains.runtime.engine import a2a_sha_authority
    monkeypatch.setattr(
        a2a_sha_authority, "build_sha_authority_payload",
        lambda *a, **_k: {"target_base_sha": LIVE_HEAD, "target_base_ref": "main"})


class _FakePrClient:
    def __init__(self, monkeypatch):
        self._monkeypatch = monkeypatch

    def get_pr(self, _n):
        return self._monkeypatch.pr_payload


def _patch_pr(monkeypatch, pr):
    monkeypatch.pr_payload = pr
    monkeypatch.setattr(
        "src.domains.runtime.issues_center._pr_vcs_client",
        lambda _repo_key: _FakePrClient(monkeypatch))


def _issue_status():
    with db_lock:
        row = db.cursor().execute(
            "SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=?",
            (REPO_KEY, ISSUE_NUMBER)).fetchone()
    return row


class TestClosedPrematurelyReworkDispatch(A2AGuardTestBase):
    def _body(self, agent="coding", with_pr=True, head_sha=None):
        payload = {
            "repository": "owner/repo",
            "account": "owner/repo",
            "issue_number": str(ISSUE_NUMBER),
            "context": "qa 发现 Required，请整改",
        }
        if with_pr:
            payload["pr_number"] = PR
        if head_sha:
            payload["head_sha"] = head_sha
        return {"agent": agent, "payload": payload}

    def setup_method(self, method):
        _clean_issue()

    def teardown_method(self):
        _clean_issue()
        super().teardown_method()

    def test_coding_rework_dispatched_when_pr_open(self, monkeypatch):
        _patch_premature(monkeypatch)
        _patch_pr(monkeypatch, {"state": "open", "head": {"sha": LIVE_HEAD}})
        _seed_closed_issue()
        client = self._setup()
        data = client.post("/api/a2a", json=self._body(
            head_sha=LIVE_HEAD)).json()
        assert data.get("seq", 0) > 0, data
        assert data.get("handoff_result") == "ok", data
        assert len(self._events_for("coding")) == 1
        detail = data.get("detail") or {}
        assert detail.get("bypass_reason") == "issue_closed_prematurely_pr_open", data
        assert detail.get("associated_pr_number") == PR, data
        assert detail.get("associated_pr_state") == "open", data
        assert detail.get("compared_head_sha") == LIVE_HEAD, data
        assert detail.get("compared_live_head_sha") == LIVE_HEAD, data
        assert detail.get("reanchor_head") is False, data
        # Issue 保持 closed，不回流阶段。
        row = _issue_status()
        assert row and row[0] == "completed", row
        assert any("bypass_reason=issue_closed_prematurely_pr_open" in (d or "")
                   for _r, d in self._skips_for()), self._skips_for()

    def test_head_advanced_still_dispatched_with_reanchor(self, monkeypatch):
        _patch_premature(monkeypatch)
        _patch_pr(monkeypatch, {"state": "open", "head": {"sha": LIVE_HEAD}})
        _seed_closed_issue()
        client = self._setup()
        data = client.post("/api/a2a", json=self._body(
            head_sha=ANCHOR_HEAD)).json()
        assert data.get("handoff_result") == "ok", data
        detail = data.get("detail") or {}
        assert detail.get("reanchor_head") is True, data
        assert detail.get("compared_head_sha") == ANCHOR_HEAD, data
        assert detail.get("compared_live_head_sha") == LIVE_HEAD, data

    def test_coding_rejected_when_pr_merged(self, monkeypatch):
        _patch_premature(monkeypatch)
        _patch_pr(monkeypatch, {"state": "closed", "merged": True,
                                "head": {"sha": LIVE_HEAD}})
        _seed_closed_issue()
        client = self._setup()
        data = client.post("/api/a2a", json=self._body()).json()
        assert data["skipped"] == "issue_closed_prematurely", data
        assert data["error_code"] == A2A_ISSUE_CLOSED, data
        detail = data.get("detail") or {}
        assert detail.get("associated_pr_number") == PR, data
        assert detail.get("associated_pr_state") == "merged", data
        assert detail.get("recovery_action") == "reopen", data
        assert detail.get("alternatives"), data
        assert self._events_for("coding") == [], "PR 已合入不得放行返工"

    def test_coding_rejected_when_pr_closed(self, monkeypatch):
        _patch_premature(monkeypatch)
        _patch_pr(monkeypatch, {"state": "closed", "head": {"sha": LIVE_HEAD}})
        _seed_closed_issue()
        client = self._setup()
        data = client.post("/api/a2a", json=self._body()).json()
        assert data["skipped"] == "issue_closed_prematurely", data
        assert (data.get("detail") or {}).get("associated_pr_state") == "closed", data
        assert self._events_for("coding") == []

    def test_coding_rejected_when_pr_unknown(self, monkeypatch):
        _patch_premature(monkeypatch)
        _patch_pr(monkeypatch, {"state": "weird", "head": {"sha": LIVE_HEAD}})
        _seed_closed_issue()
        client = self._setup()
        data = client.post("/api/a2a", json=self._body()).json()
        assert data["skipped"] == "issue_closed_prematurely", data
        assert (data.get("detail") or {}).get("associated_pr_state") == "unknown", data
        assert self._events_for("coding") == []

    def test_coding_rejected_without_pr(self, monkeypatch):
        # 提前关闭但无关联 PR：无 PR 生命周期可依，维持拒绝。
        monkeypatch.setattr(idem, "_vcs_issue_state", lambda *a: "closed")
        monkeypatch.setattr(pr_issue_auto_close, "has_pending_close_for_issue",
                            lambda *a, **_k: True)
        _seed_closed_issue()
        client = self._setup()
        data = client.post("/api/a2a", json=self._body(with_pr=False)).json()
        assert data["skipped"] == "issue_closed_prematurely", data
        assert self._events_for("coding") == []

    def test_qa_review_path_unchanged(self, monkeypatch):
        _patch_premature(monkeypatch)
        _patch_pr(monkeypatch, {"state": "open", "head": {"sha": LIVE_HEAD}})
        _seed_closed_issue()
        client = self._setup()
        data = client.post("/api/a2a", json=self._body(agent="qa")).json()
        assert data.get("seq", 0) > 0, data
        assert data.get("handoff_result") == "ok", data
        assert len(self._events_for("qa")) == 1