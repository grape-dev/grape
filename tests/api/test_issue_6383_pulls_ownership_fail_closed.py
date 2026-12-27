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
    "repo_key": "gitcode:mine/own",
}


def _stub(monkeypatch, *, origin: str = "", explicit=None) -> list:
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
    calls = _stub(monkeypatch)
    exc = gra._agent_pull_foreign_denial(
        _LINKED_USER, "gitcode", "someone", "other", 7,
        {"head": {"ref": f"feat/issue-{_TASK}"}})
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert calls == [(7, _TASK)], "关联仓不应采信分支名兜底"


def test_upstream_detail_unavailable_fails_closed(monkeypatch):
    _stub(monkeypatch)
    exc = gra._agent_pull_foreign_denial(
        _LINKED_USER, "gitcode", "someone", "other", 7, None)
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert exc.detail.get("reason") == "pr_ownership_unverifiable"
    assert exc.detail.get("required_credential") == "user_level"


def test_explicit_issue_link_allows(monkeypatch):
    calls = _stub(monkeypatch, explicit=[_TASK])
    assert gra._agent_pull_foreign_denial(
        _LINKED_USER, "gitcode", "someone", "other", 7,
        {"head": {"ref": "whatever"}}) is None
    assert calls == []


def test_origin_task_allows(monkeypatch):
    calls = _stub(monkeypatch, origin=_LINKED_USER["session_key"])
    assert gra._agent_pull_foreign_denial(
        _LINKED_USER, "gitcode", "someone", "other", 7,
        {"head": {"ref": "whatever"}}) is None
    assert calls == []


def test_session_repo_keeps_branch_fallback(monkeypatch):
    calls = _stub(monkeypatch)
    _mine = dict(_LINKED_USER)
    assert gra._agent_pull_foreign_denial(
        _mine, "gitcode", "mine", "own", 7,
        {"head": {"ref": f"feat/issue-{_TASK}"}}) is None
    assert calls == []


def test_linked_repo_without_task_context_fails_closed(monkeypatch):
    monkeypatch.setattr("src.domains.runtime.vcs.release_guard.resolve_session_task_issue",
                        lambda user: None)
    exc = gra._agent_pull_foreign_denial(
        _LINKED_USER, "gitcode", "someone", "other", 7,
        {"head": {"ref": "feat/issue-1"}})
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert exc.detail.get("reason") == "pr_ownership_no_task_context"
    assert exc.detail.get("required_credential") == "user_level"


def test_session_owned_repo_without_task_context_allowed(monkeypatch):
    monkeypatch.setattr("src.domains.runtime.vcs.release_guard.resolve_session_task_issue",
                        lambda user: None)
    user = dict(_LINKED_USER, repo_key="gitcode:someone/other")
    assert gra._agent_pull_foreign_denial(
        user, "gitcode", "someone", "other", 7, {"head": {"ref": "any"}}) is None
