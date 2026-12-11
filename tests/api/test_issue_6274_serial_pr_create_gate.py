"""Issue #6274 问题 3：coding 侧建 PR 放行闸门接线（create_pull 消费放行判定）。

回归背景：`serial_pr_release_allowed()` 原先无任何消费者，`GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT`
只能把指标归 0，coding 侧没有据此放行的闸门。本用例锁定 `create_pull` 在 worker 会话 +
`feat/issue-N` 分支时消费 `serial_pr_creation_allowed()`：默认阻塞后序 issue 建 PR，
开启超时解除串行后放行。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from src.api import git_repo_api as api
from src.api.git_repo_api import PRCreateBody

WORKER = {"auth_type": "session_token", "username": "bot", "id": "u1"}


def _body(head="feat/issue-902"):
    return PRCreateBody(title="T", head=head, base="main")


@pytest.fixture(autouse=True)
def _no_release_guard(monkeypatch):
    monkeypatch.setattr(api, "_release_guard_reject", lambda *a, **k: None)


def test_create_pull_blocks_worker_feat_branch_when_serial_blocked(monkeypatch):
    calls = []
    monkeypatch.setattr(api, "_vcs_req", lambda *a, **k: calls.append(1) or {"ok": True})
    monkeypatch.setattr(api._runtime_public, "serial_pr_creation_allowed", lambda rk, num: {
        "allowed": False, "reason": "serial_pr_blocked",
        "blocked": [{"issue_id": "#900", "pr_number": 101,
                     "reason": "pr_pending_review", "age_hours": 5.0}],
        "blocked_count": 1, "oldest_pr": 101, "max_age_hours": 5.0})
    with pytest.raises(HTTPException) as exc:
        api.create_pull(owner="o", repo="r", body=_body(), user=WORKER, p="gitcode")
    assert exc.value.status_code == 409
    assert exc.value.detail["reason"] == "serial_pr_blocked"
    assert exc.value.detail["blocked"][0]["issue_id"] == "#900"
    assert calls == []  # 闸门在 VCS 调用前拦截


def test_create_pull_release_on_timeout_passes_gate(monkeypatch):
    calls = []

    def _fake_req(*a, **k):
        calls.append(1)
        return {"ok": True, "number": 7}

    monkeypatch.setattr(api, "_vcs_req", _fake_req)
    monkeypatch.setattr(api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(api._runtime_public, "serial_pr_creation_allowed", lambda rk, num: {
        "allowed": True, "reason": "release_on_timeout", "blocked": []})
    resp = api.create_pull(owner="o", repo="r", body=_body(), user=WORKER, p="gitcode")
    assert resp == {"ok": True, "number": 7}
    assert calls == [1]


def test_create_pull_non_feat_branch_skips_gate(monkeypatch):
    calls = []

    def _fake_req(*a, **k):
        calls.append(1)
        return {"ok": True, "number": 8}

    monkeypatch.setattr(api, "_vcs_req", _fake_req)
    monkeypatch.setattr(api, "_repo_token", lambda *a, **k: "tok")

    def _boom(*a, **k):
        raise AssertionError("非 feat/issue-N 分支不得触发放行闸门")

    monkeypatch.setattr(api._runtime_public, "serial_pr_creation_allowed", _boom)
    resp = api.create_pull(owner="o", repo="r", body=_body("feature"), user=WORKER, p="gitcode")
    assert resp == {"ok": True, "number": 8}