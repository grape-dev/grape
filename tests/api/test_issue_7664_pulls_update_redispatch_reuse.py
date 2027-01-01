"""Issue #7664：重派恢复任务复用同 Issue 同 head 承载 PR 时 pulls update 归属校验。

回归背景：重派恢复任务被分配新 task，复用前序任务创建的 open 承载 PR（同 Issue、
同 head），任务归属校验按当前 task 拒绝 403。放行分支要求目标 PR 结构化关联 Issue
与当前任务 Issue 相同，且 head 指向该 Issue 任务分支；跨 Issue 或 head 不一致仍拒绝。
非本任务 PR 的拒绝原因与文案需与 token 权限不足区分。
"""
import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH",
                      os.path.join(ROOT, "data", "test_issue_7664_ownership.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi import HTTPException

import src.api.git_repo_api as gra
import src.domains.runtime.vcs.release_guard as rg
from src.api.db_setup import init_database
from src.kernel import outbound_ledger as ol

init_database()

_TASK = 32
_USER = {
    "id": "u-owner",
    "username": "worker",
    "auth_type": "session_token",
    "agent_type": "coding",
    "session_key": "task:t-7664",
    "repo_key": "gitcode:mine/own",
}
_LINKED_TARGET = ("someone", "other")


def _stub(monkeypatch, *, task_issue_id=str(_TASK), env=None,
          origin="task:t-old", foreign_calls=None):
    monkeypatch.setattr(
        rg, "_read_task_context_row",
        lambda key: (task_issue_id, json.dumps(env) if env is not None else "{}"))
    monkeypatch.setattr(gra, "_pr_origin_task", lambda *a, **k: origin)
    monkeypatch.setattr(ol, "session_touched_pr", lambda *a, **k: False)
    if foreign_calls is not None:
        def _foreign(number, task):
            foreign_calls.append((number, task))
            return gra._agent_write_error("pulls_update_foreign_pr", "foreign pull request")
        monkeypatch.setattr(gra, "_agent_pull_foreign_denied", _foreign)


def _update(monkeypatch, *, pr_detail, number=33, foreign_calls=None, **kwargs):
    _stub(monkeypatch, foreign_calls=foreign_calls, **kwargs)
    exc = gra._agent_pull_foreign_denial(
        _USER, "gitcode", *_LINKED_TARGET, number, pr_detail)
    return exc, foreign_calls or []


def test_same_issue_same_head_carry_pr_allows_redispatch_update(monkeypatch):
    foreign = []
    exc, calls = _update(
        monkeypatch, number=33, foreign_calls=foreign,
        pr_detail={"number": 33, "inner_issue_nums": "someone/other#32",
                   "head": {"ref": "feat/issue-32-r2"}})
    assert exc is None and calls == []


def test_cross_issue_carry_pr_still_denied(monkeypatch):
    foreign = []
    exc, calls = _update(
        monkeypatch, number=33, foreign_calls=foreign,
        pr_detail={"number": 33, "inner_issue_nums": "someone/other#99",
                   "head": {"ref": "feat/issue-99"}})
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert calls == [(33, _TASK)]


def test_same_issue_head_mismatch_still_denied(monkeypatch):
    foreign = []
    exc, calls = _update(
        monkeypatch, number=33, foreign_calls=foreign,
        pr_detail={"number": 33, "inner_issue_nums": "someone/other#32",
                   "head": {"ref": "feat/issue-99-r2"}})
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert calls == [(33, _TASK)]


def test_foreign_denial_reason_distinguishes_from_token_permission(monkeypatch):
    _stub(monkeypatch)
    exc = gra._agent_pull_foreign_denial(
        _USER, "gitcode", *_LINKED_TARGET, 33,
        {"number": 33, "inner_issue_nums": "someone/other#99",
         "head": {"ref": "feat/issue-99"}})
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    detail = exc.detail
    assert detail["error_code"] == "session_token_scope_denied"
    assert detail["reason"] == "pulls_update_foreign_pr"
    assert "不属于本任务" in detail["message"]
    assert "非 token 权限不足" in detail["message"]