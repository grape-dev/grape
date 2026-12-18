"""Issue #6383 / A9：PR 归属判定收敛为 fail-closed。

回归背景（架构复审 F1）：`pulls:update` 下放到关联仓后，归属判定靠三个信号，其中
head 分支名由写入方自由命名、上游详情读不到时直接放行（fail-open）。撞号或上游 5xx
即可改写他人 PR 的 title/body。

口径：
- 权威信号 = PR 显式 `issues` 关联 / 台账 `origin_task`；
- head 分支名仅对**会话仓**保留为兜底，关联仓（跨仓）不再采信；
- 上游 PR 详情不可用 → fail-closed 拒绝（`reason=pr_ownership_unverifiable`）。
"""
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH",
                      os.path.join(ROOT, "data", "test_issue_6383_ownership.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi import HTTPException

import src.api.git_repo_api as gra
from src.api.db_setup import init_database

init_database()

_TASK = 6560
_LINKED_USER = {
    "id": "u-owner",
    "username": "worker",
    "auth_type": "session_token",
    "session_key": "task:t-6383",
    # 会话仓 = mine/own；被写目标是关联仓 someone/other（跨仓场景）
    "repo_key": "gitcode:mine/own",
}


def _stub(monkeypatch, *, origin: str = "", explicit=None) -> list:
    """把归属判定的外部信号全部替换为可控桩，并记录「判为外来 PR」的调用。"""
    calls: list = []

    import src.domains.runtime.vcs.release_guard as _rg

    monkeypatch.setattr(_rg, "resolve_session_task_issue", lambda user: _TASK)
    monkeypatch.setattr(_rg, "_read_task_context_row", lambda key: (str(_TASK), ""))
    monkeypatch.setattr(gra, "_pr_explicit_issue_nums", lambda detail: list(explicit or []))
    monkeypatch.setattr(gra, "_pr_origin_task", lambda p, o, r, n: origin)

    def _foreign(number, task):
        calls.append((number, task))
        return gra._agent_write_error("pulls_update_foreign_pr", "foreign pull request")

    monkeypatch.setattr(gra, "_agent_pull_foreign_denied", _foreign)
    return calls


def test_linked_repo_branch_collision_is_denied(monkeypatch):
    """关联仓 + head 分支撞号（`feat/issue-<本任务>`）不再算归属。"""
    calls = _stub(monkeypatch)
    exc = gra._agent_pull_foreign_denial(
        _LINKED_USER, "gitcode", "someone", "other", 7,
        {"head": {"ref": f"feat/issue-{_TASK}"}})
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert calls == [(7, _TASK)], "关联仓不应采信分支名兜底"


def test_upstream_detail_unavailable_fails_closed(monkeypatch):
    """上游 PR 详情不可用（None）→ fail-closed 拒绝，不再放行。"""
    _stub(monkeypatch)
    exc = gra._agent_pull_foreign_denial(
        _LINKED_USER, "gitcode", "someone", "other", 7, None)
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert exc.detail.get("reason") == "pr_ownership_unverifiable"
    assert exc.detail.get("required_credential") == "user_level"


def test_explicit_issue_link_allows(monkeypatch):
    """PR 显式关联本任务 Issue → 放行（权威信号）。"""
    calls = _stub(monkeypatch, explicit=[_TASK])
    assert gra._agent_pull_foreign_denial(
        _LINKED_USER, "gitcode", "someone", "other", 7,
        {"head": {"ref": "whatever"}}) is None
    assert calls == []


def test_origin_task_allows(monkeypatch):
    """台账 origin_task == 本会话 → 放行（权威信号）。"""
    calls = _stub(monkeypatch, origin=_LINKED_USER["session_key"])
    assert gra._agent_pull_foreign_denial(
        _LINKED_USER, "gitcode", "someone", "other", 7,
        {"head": {"ref": "whatever"}}) is None
    assert calls == []


def test_session_repo_keeps_branch_fallback(monkeypatch):
    """会话仓保留分支名兜底（本仓内写面本就全放行，兜底只影响归属判定）。"""
    calls = _stub(monkeypatch)
    _mine = dict(_LINKED_USER)
    assert gra._agent_pull_foreign_denial(
        _mine, "gitcode", "mine", "own", 7,
        {"head": {"ref": f"feat/issue-{_TASK}"}}) is None
    assert calls == []


def test_linked_repo_without_task_context_fails_closed(monkeypatch):
    """CS3-08：关联仓 + 无 Issue 上下文（chat 等）→ fail-closed，不得改写他人 PR。"""
    monkeypatch.setattr("src.domains.runtime.vcs.release_guard.resolve_session_task_issue",
                        lambda user: None)
    exc = gra._agent_pull_foreign_denial(
        _LINKED_USER, "gitcode", "someone", "other", 7,
        {"head": {"ref": "feat/issue-1"}})
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert exc.detail.get("reason") == "pr_ownership_no_task_context"
    assert exc.detail.get("required_credential") == "user_level"


def test_session_owned_repo_without_task_context_allowed(monkeypatch):
    """会话仓自带归属，无 Issue 上下文时保持放行（旧行为不变）。"""
    monkeypatch.setattr("src.domains.runtime.vcs.release_guard.resolve_session_task_issue",
                        lambda user: None)
    user = dict(_LINKED_USER, repo_key="gitcode:someone/other")
    assert gra._agent_pull_foreign_denial(
        user, "gitcode", "someone", "other", 7, {"head": {"ref": "any"}}) is None
