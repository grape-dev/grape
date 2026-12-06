# -*- coding: utf-8 -*-
"""Issue #6102：pulls create auto_close_issues=true 合并时关闭 + 误关可区分原因。

覆盖：
- GitCode（AUTO_CLOSE_ISSUES_AT_CREATE）建 PR 阶段不上传关闭开关，只登记 pending；
- pull_request_merged 事件认领并关闭登记 Issue，且不重复关闭；
- A2A 生命周期门禁在「已关闭但 PR 未合入」时返回 issue_closed_prematurely，
  真实收口仍返回 issue_closed。
"""
from __future__ import annotations

import pytest

from src.domains.runtime import pr_issue_auto_close as pac

RK = "gitcode:test/i6102"


def _clean():
    with pac.db_lock:
        c = pac.db.cursor()
        c.execute("DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key=?", (RK,))
        pac.db.commit()


class _FakeClient:
    def __init__(self):
        self.states = {}
        self.closed = []

    def get_issue_state(self, issue_number):
        return self.states.get(str(issue_number), "open")

    def close_issue(self, issue_number):
        self.closed.append(issue_number)
        self.states[str(issue_number)] = "closed"
        return {"number": issue_number}


@pytest.fixture(autouse=True)
def _cleanup():
    _clean()
    yield
    _clean()


def test_register_and_close_pending_on_merge(monkeypatch):
    fake = _FakeClient()
    monkeypatch.setattr(pac, "_client_for", lambda repo_key: fake)

    assert pac.register_pending_close(RK, 7, [55, "56"]) == 2
    assert pac.has_pending_close_for_issue(RK, 55) is True

    result = pac.close_pending_on_merge(RK, 7)
    assert sorted(result["closed"]) == ["55", "56"]
    assert sorted(fake.closed) == ["55", "56"]
    # 已关闭后不再重复执行
    assert pac.close_pending_on_merge(RK, 7)["closed"] == []
    assert pac.has_pending_close_for_issue(RK, 55) is False


def test_close_pending_no_registration_is_noop(monkeypatch):
    called = []
    monkeypatch.setattr(pac, "_client_for", lambda repo_key: called.append(repo_key))
    assert pac.close_pending_on_merge(RK, 999) == {"closed": [], "failed": [], "skipped": []}
    assert called == []


def test_create_pull_defers_gitcode_auto_close_and_registers(monkeypatch):
    from src.api import git_repo_api as api
    from src.api.git_repo_api import PRCreateBody

    captured = {}

    def _fake_req(provider, method, url, token, body=None):
        captured["payload"] = body
        return {"number": 8}

    monkeypatch.setattr(api, "_vcs_req", _fake_req)
    monkeypatch.setattr(api, "_repo_token", lambda owner, repo, user, provider: "tok")
    monkeypatch.setattr(api, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(api, "_release_guard_reject", lambda *a, **k: None)
    import src.api.qa_gate as qg
    monkeypatch.setattr(qg, "collect_qa_failures", lambda repo_key, related: [])

    body = PRCreateBody(
        title="feat: #6102", head="feat/x", base="weekly-mys",
        body="Closes #55", related_issue_nums=[55], auto_close_issues=True)
    api.create_pull(owner="test", repo="i6102", body=body,
                    user={"id": "u", "username": "bot"}, p="gitcode")

    # 建 PR 阶段不得把关闭开关传到上游
    assert captured["payload"].get("close_related_issue") is False, captured["payload"]
    # 关联关系仍保留（inner_issue_nums）
    assert "inner_issue_nums" in captured["payload"], captured["payload"]

    with pac.db_lock:
        c = pac.db.cursor()
        c.execute(
            "SELECT issue_number, status FROM grape_t_pr_issue_auto_close "
            "WHERE repo_key=? AND pr_number=? ORDER BY issue_number", (RK, 8))
        rows = c.fetchall()
    assert rows == [("55", "pending")], rows


def test_lifecycle_reports_prematurely_when_pending_close(monkeypatch):
    from src.api import a2a_dispatch_idempotency as aid

    pac.register_pending_close(RK, 9, [77])

    out = aid.check_issue_lifecycle(RK, 77, state_reader=lambda *_: "closed")
    assert out["code"] == aid.A2A_ISSUE_CLOSED_PREMATURELY_REASON
    assert out.get("premature") is True

    # 无 pending 登记 → 维持真实收口 issue_closed
    out2 = aid.check_issue_lifecycle(RK, 78, state_reader=lambda *_: "closed")
    assert out2["code"] == aid.A2A_ISSUE_CLOSED_REASON
    assert not out2.get("premature")