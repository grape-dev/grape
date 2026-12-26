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
    exc, foreign = _update(monkeypatch, task_issue_id="#pr_11_scene",
                           env={"ISSUE_NUMBER": "9", "PR_NUMBER": "11"},
                           explicit=[9])
    assert exc is None and foreign == []


def test_task_pr_binding_in_session_repo_identifies_target(monkeypatch):
    exc, foreign = _update(monkeypatch, target=_SESSION_REPO, number=11,
                           task_issue_id="#pr_11_scene")
    assert exc is None and foreign == []


def test_injected_pr_in_session_repo_identifies_target(monkeypatch):
    exc, foreign = _update(monkeypatch, target=_SESSION_REPO, number=11,
                           env={"PR_NUMBER": "11"})
    assert exc is None and foreign == []


def test_same_session_pr_write_event_allows_linked_pull(monkeypatch):
    _record("pr_write", "note-6911a", issue_number=11)
    exc, foreign = _update(monkeypatch, number=11)
    assert exc is None and foreign == []


def test_created_pull_ledger_row_allows_linked_pull(monkeypatch):
    _record("pr", "11", issue_number=11)
    exc, foreign = _update(monkeypatch, number=11)
    assert exc is None and foreign == []


def test_issue_comment_number_space_is_not_pr_evidence(monkeypatch):
    _record("issue_comment", "note-6911b", issue_number=11)
    exc, foreign = _update(monkeypatch, number=11)
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert exc.detail.get("reason") == "pr_ownership_no_task_context"
    assert foreign == []


def test_cross_repo_same_number_binding_does_not_allow(monkeypatch):
    exc, foreign = _update(monkeypatch, target=_LINKED_REPO_TARGET, number=11,
                           task_issue_id="#pr_11_scene")
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert exc.detail.get("reason") == "pr_ownership_no_task_context"
    assert foreign == []


def test_chat_session_has_no_write_context(monkeypatch):
    _record("pr_write", "note-6911c", issue_number=11)
    _stub(monkeypatch, task_issue_id="#pr_11_scene",
          env={"ISSUE_NUMBER": "9", "PR_NUMBER": "11"})
    chat_user = {**_USER, "agent_type": "chat"}
    ctx = rg.resolve_session_write_context(
        chat_user, provider="gitcode", repo_key=_LINKED_REPO_KEY, pr_number=11)
    assert ctx["recognized"] == []
    assert ctx["session_pr_write"] is False


def test_task_binding_still_allows_explicit_issue_link(monkeypatch):
    exc, foreign = _update(monkeypatch, task_issue_id="9", explicit=[9])
    assert exc is None and foreign == []


def test_no_context_fails_closed_with_source_field_list(monkeypatch):
    exc, foreign = _update(monkeypatch)
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert exc.detail.get("reason") == "pr_ownership_no_task_context"
    assert exc.detail.get("context", {}).get("recognized") == []
    assert set(exc.detail.get("context", {}).get("unrecognized") or []) == {
        "task_binding", "task_pr_binding", "session_issue_number",
        "session_pr_number", "session_pr_write"}
    assert foreign == []


def test_context_for_foreign_pull_still_denied(monkeypatch):
    exc, foreign = _update(monkeypatch, env={"ISSUE_NUMBER": "9"})
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert foreign == [(11, 9)]


def test_upstream_detail_unavailable_with_injected_context_fails_closed(monkeypatch):
    exc, foreign = _update(monkeypatch, env={"ISSUE_NUMBER": "9"}, pr_detail=None)
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert exc.detail.get("reason") == "pr_ownership_unverifiable"
    assert foreign == []


def test_session_repo_without_context_is_not_rejected(monkeypatch):
    _stub(monkeypatch)
    assert gra._agent_pull_foreign_denial(
        _USER, "gitcode", *_SESSION_REPO, 11, {"head": {"ref": "any"}}) is None


def test_session_repo_other_pull_with_anchor_is_foreign(monkeypatch):
    exc, foreign = _update(monkeypatch, target=_SESSION_REPO, number=11,
                           env={"ISSUE_NUMBER": "9"},
                           pr_detail={"head": {"ref": "feat/issue-99"}})
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert foreign == [(11, 9)]


def test_comment_gate_ignores_self_recorded_pr_write(monkeypatch):
    _stub(monkeypatch, explicit=[], origin="")
    _record("pr_write", "note-self-auth", issue_number=11)
    denied = gra._agent_pull_foreign_denial(
        _USER, "gitcode", *_LINKED_REPO_TARGET, 11, _DEFAULT_DETAIL,
        ignore_session_write=True)
    assert isinstance(denied, HTTPException) and denied.status_code == 403
    allowed = gra._agent_pull_foreign_denial(
        _USER, "gitcode", *_LINKED_REPO_TARGET, 11, _DEFAULT_DETAIL)
    assert allowed is None
