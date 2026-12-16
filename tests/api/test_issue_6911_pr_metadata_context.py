"""Issue #6911：PR 元数据写的 Issue 上下文判定改为多源聚合。

回归背景：PR 订阅任务的 agent_tasks.issue_id 是伪键（`#pr_<n>_<scene>`），真实
Issue 由 env_extra 注入 ISSUE_NUMBER；同会话也可能已成功写过该 PR。守卫只认
issue_id 时把这些会话误判为「没有 Issue 上下文」，关联仓的 pulls update 被
fail-closed 拒绝。

号段边界：PR 号与 Issue 号是两个独立空间，任务 PR 绑定/注入 PR_NUMBER 仅在目标
就是会话仓时采信；台账写事件只认 PR 号段的行（`pr` / `pr_write`），Issue 目标写
（`issue_comment` + Issue 号）不作 PR 证据。
"""
import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH",
                      os.path.join(ROOT, "data", "test_issue_6911_context.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi import HTTPException

import src.api.git_repo_api as gra
import src.domains.runtime.vcs.release_guard as rg
from src.api.db_setup import init_database
from src.kernel import outbound_ledger as ol
from src.kernel.session_manager import db, db_lock

init_database()

_LINKED_REPO_TARGET = ("someone", "other")
_LINKED_REPO_KEY = "gitcode:someone/other"
_SESSION_REPO = ("mine", "own")
_SESSION_REPO_KEY = "gitcode:mine/own"

ol._ensure_table()


def _purge_ledger():
    with ol._TTL_LOCK:
        ol._TTL_SET.clear()
    with db_lock:
        c = db.cursor()
        for rk in (_LINKED_REPO_KEY, _SESSION_REPO_KEY):
            c.execute("DELETE FROM outbound_content_ledger WHERE repo_key=?", (rk,))
        db.commit()


@pytest.fixture(autouse=True)
def _clean_ledger():
    _purge_ledger()
    yield
_USER = {
    "id": "u-owner",
    "username": "worker",
    "auth_type": "session_token",
    "agent_type": "coding",
    "session_key": "task:t-6911",
    "repo_key": "gitcode:mine/own",
}


def _stub(monkeypatch, *, task_issue_id="", env=None, explicit=None, origin="",
          foreign_calls=None):
    """替换任务行与上游归属信号；台账读路径走真实 SQL。"""
    monkeypatch.setattr(
        rg, "_read_task_context_row",
        lambda key: (task_issue_id, json.dumps(env) if env is not None else ""))
    monkeypatch.setattr(gra, "_pr_explicit_issue_nums", lambda detail: list(explicit or []))
    monkeypatch.setattr(gra, "_pr_origin_task", lambda p, o, r, n: origin)
    if foreign_calls is not None:
        def _foreign(number, task):
            foreign_calls.append((number, task))
            return gra._agent_write_error("pulls_update_foreign_pr", "foreign pull request")
        monkeypatch.setattr(gra, "_agent_pull_foreign_denied", _foreign)


_DEFAULT_DETAIL = {"head": {"ref": "feat/issue-9"}}


def _update(monkeypatch, *, user=None, target=_LINKED_REPO_TARGET, number=11,
            pr_detail=_DEFAULT_DETAIL, **kwargs):
    foreign_calls = []
    _stub(monkeypatch, foreign_calls=foreign_calls, **kwargs)
    exc = gra._agent_pull_foreign_denial(
        user or _USER, "gitcode", *target, number, pr_detail)
    return exc, foreign_calls


def _record(content_type, content_id, *, issue_number, repo_key=_LINKED_REPO_KEY,
            origin_task="task:t-6911"):
    ol.record_outbound("gitcode", repo_key, content_type, content_id,
                       issue_number=str(issue_number), origin_task=origin_task,
                       content_hash="h")


def test_injected_issue_and_pr_allow_linked_repo_update(monkeypatch):
    """伪键任务 + env 注入 ISSUE_NUMBER=9，PR 显式关联 Issue 9 → 放行。"""
    exc, foreign = _update(monkeypatch, task_issue_id="#pr_11_scene",
                           env={"ISSUE_NUMBER": "9", "PR_NUMBER": "11"},
                           explicit=[9])
    assert exc is None and foreign == []


def test_task_pr_binding_in_session_repo_identifies_target(monkeypatch):
    """PR 订阅伪键绑定 PR #11，目标就在会话仓 → 放行。"""
    exc, foreign = _update(monkeypatch, target=_SESSION_REPO, number=11,
                           task_issue_id="#pr_11_scene")
    assert exc is None and foreign == []


def test_injected_pr_in_session_repo_identifies_target(monkeypatch):
    """会话注入 PR_NUMBER=11 且目标在会话仓 → 放行。"""
    exc, foreign = _update(monkeypatch, target=_SESSION_REPO, number=11,
                           env={"PR_NUMBER": "11"})
    assert exc is None and foreign == []


def test_same_session_pr_write_event_allows_linked_pull(monkeypatch):
    """同会话已在关联仓写过该 PR（pr_write 台账行）→ 归属成立（真实 SQL）。"""
    _record("pr_write", "note-6911a", issue_number=11)
    exc, foreign = _update(monkeypatch, number=11)
    assert exc is None and foreign == []


def test_created_pull_ledger_row_allows_linked_pull(monkeypatch):
    """同会话建 PR 的台账行（pr + content_id=PR 号）→ 归属成立（真实 SQL）。"""
    _record("pr", "11", issue_number=11)
    exc, foreign = _update(monkeypatch, number=11)
    assert exc is None and foreign == []


def test_issue_comment_number_space_is_not_pr_evidence(monkeypatch):
    """Issue 目标评论（issue_comment + Issue 号 11）不得成为 PR #11 的归属证据。"""
    _record("issue_comment", "note-6911b", issue_number=11)
    exc, foreign = _update(monkeypatch, number=11)
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert exc.detail.get("reason") == "pr_ownership_no_task_context"
    assert foreign == []


def test_cross_repo_same_number_binding_does_not_allow(monkeypatch):
    """任务绑定 PR #11 在会话仓，不能放行关联仓里编号同为 11 的 PR。"""
    exc, foreign = _update(monkeypatch, target=_LINKED_REPO_TARGET, number=11,
                           task_issue_id="#pr_11_scene")
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert exc.detail.get("reason") == "pr_ownership_no_task_context"
    assert foreign == []


def test_chat_session_has_no_write_context(monkeypatch):
    """chat 会话不承载任务 Issue：即便台账有写事件，也判为无上下文。"""
    _record("pr_write", "note-6911c", issue_number=11)
    _stub(monkeypatch, task_issue_id="#pr_11_scene",
          env={"ISSUE_NUMBER": "9", "PR_NUMBER": "11"})
    chat_user = {**_USER, "agent_type": "chat"}
    ctx = rg.resolve_session_write_context(
        chat_user, provider="gitcode", repo_key=_LINKED_REPO_KEY, pr_number=11)
    assert ctx["recognized"] == []
    assert ctx["session_pr_write"] is False


def test_task_binding_still_allows_explicit_issue_link(monkeypatch):
    """任务绑定 Issue 命中 PR 显式关联 → 放行（既有权威信号不变）。"""
    exc, foreign = _update(monkeypatch, task_issue_id="9", explicit=[9])
    assert exc is None and foreign == []


def test_no_context_fails_closed_with_source_field_list(monkeypatch):
    """五类来源全未命中 → fail-closed，拒绝响应列出已识别/未识别字段。"""
    exc, foreign = _update(monkeypatch)
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert exc.detail.get("reason") == "pr_ownership_no_task_context"
    assert exc.detail.get("context", {}).get("recognized") == []
    assert set(exc.detail.get("context", {}).get("unrecognized") or []) == {
        "task_binding", "task_pr_binding", "session_issue_number",
        "session_pr_number", "session_pr_write"}
    assert foreign == []


def test_context_for_foreign_pull_still_denied(monkeypatch):
    """有 Issue 锚点但目标 PR 无归属证据（无关联、无台账）→ 仍按外来 PR 拒绝。"""
    exc, foreign = _update(monkeypatch, env={"ISSUE_NUMBER": "9"})
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert foreign == [(11, 9)]


def test_upstream_detail_unavailable_with_injected_context_fails_closed(monkeypatch):
    """有 Issue 锚点但上游详情读不到 → 无法核验归属，保持 fail-closed。"""
    exc, foreign = _update(monkeypatch, env={"ISSUE_NUMBER": "9"}, pr_detail=None)
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert exc.detail.get("reason") == "pr_ownership_unverifiable"
    assert foreign == []


def test_session_repo_without_context_is_not_rejected(monkeypatch):
    """会话仓自带归属，无 Issue 锚点时保持放行（旧行为不变）。"""
    _stub(monkeypatch)
    assert gra._agent_pull_foreign_denial(
        _USER, "gitcode", *_SESSION_REPO, 11, {"head": {"ref": "any"}}) is None


def test_session_repo_other_pull_with_anchor_is_foreign(monkeypatch):
    """会话仓里有 Issue 锚点但目标 PR 无归属证据 → 按外来 PR 拒绝（旧行为不变）。"""
    exc, foreign = _update(monkeypatch, target=_SESSION_REPO, number=11,
                           env={"ISSUE_NUMBER": "9"},
                           pr_detail={"head": {"ref": "feat/issue-99"}})
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert foreign == [(11, 9)]


def test_comment_gate_ignores_self_recorded_pr_write(monkeypatch):
    """评论入账前复用同一归属判定：仅凭同会话 pr_write 不能自证归属。

    关联仓外来 PR 上先评论会写 pr_write；若不忽略它，评论即可自授权改 PR
    （#6383 归属阈值被绕过）。ignore_session_write=True 时必须仍判外来。
    """
    _stub(monkeypatch, explicit=[], origin="")
    _record("pr_write", "note-self-auth", issue_number=11)
    denied = gra._agent_pull_foreign_denial(
        _USER, "gitcode", *_LINKED_REPO_TARGET, 11, _DEFAULT_DETAIL,
        ignore_session_write=True)
    assert isinstance(denied, HTTPException) and denied.status_code == 403
    allowed = gra._agent_pull_foreign_denial(
        _USER, "gitcode", *_LINKED_REPO_TARGET, 11, _DEFAULT_DETAIL)
    assert allowed is None
