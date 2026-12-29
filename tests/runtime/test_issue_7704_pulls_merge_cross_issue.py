"""Issue #7704：`pulls merge` 消费 allow_cross_issue 与会话 token 受控放行/解绑通道。

覆盖：
1. 跨 Issue 关联 PR 未传开关 → 409，错误体含参数名、所需角色与 next_step；
2. 同仓会话 + 目标 Issue 存在 + allow_cross_issue=true → 放行合入、落审计并回显；
3. allow_cross_issue=true 但目标 Issue 不存在 → 仍 409（fail-closed）；
4. 跨仓会话 + allow_cross_issue=true → 403，含参数名与所需角色；
5. 会话 token 对同一任务 PR 的无关 Issue 可受控 unlink（落审计）；非本任务 PR 403。
"""
import os
import sqlite3
import threading

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_7704.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi import HTTPException
from fastapi.testclient import TestClient

import src.api.git_repo_api as git_repo_api
from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.runtime.migrations.release_guard_audit_table import _DDL, _INDEXES
from src.domains.runtime.vcs import release_guard

TASK = 7704
LINKED = 8888
PR = 123
HEAD = "b" * 40


def _user(repo_key="gitcode:o/hello", **kw):
    base = {"id": 1, "username": "bot", "auth_type": "session_token",
            "agent_type": "sre", "session_key": "t-7704", "repo_key": repo_key}
    base.update(kw)
    return base


def _audit_db(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(_DDL)
    for idx in _INDEXES:
        conn.execute(idx)
    conn.commit()
    lock = threading.RLock()
    monkeypatch.setattr(release_guard, "_audit_db_target",
                        lambda: (conn, lock, "grape_t_release_guard_cross_issue_audit"))
    return conn


def _rows(conn):
    return conn.execute(
        "SELECT session_key, task_issue, target_issue, operation, repo_key "
        "FROM grape_t_release_guard_cross_issue_audit").fetchall()


def _wire_merge(monkeypatch, *, issues=(LINKED,), probe_missing=False,
                user=None, conn=None):
    calls = []
    detail = {
        "number": PR,
        "issues": [{"number": n} for n in issues],
        "head": {"sha": HEAD, "ref": f"feat/issue-{TASK}"},
        "base": {"ref": "weekly-mys", "sha": "c" * 40},
        "mergeable": True,
        "can_merge_check": True,
        "mergeable_state": {
            "approval_reviewers_required_passed": True,
            "merge_request_switch": {"approval_required_reviewers_count": 0},
        },
    }

    def _fake_vcs(provider, method, url, token=None, payload=None, *a, **k):
        calls.append((method, url, payload))
        if method == "GET" and "/issues/" in url:
            if probe_missing:
                raise HTTPException(status_code=404, detail={"code": 404, "message": "Not Found"})
            return {"number": LINKED, "title": "linked"}
        if method == "PUT" and url.endswith("/merge"):
            return {"merged": True, "sha": HEAD}
        raise AssertionError(f"unexpected upstream call {method} {url}")

    monkeypatch.setattr(git_repo_api, "_fetch_pull_detail", lambda *a, **k: dict(detail))
    monkeypatch.setattr(git_repo_api, "_pre_merge_qa_gate", lambda *a, **k: None)
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(git_repo_api, "_provider_branch_tip",
                        lambda *a, **k: {"exists": True, "sha": HEAD, "source": "branch"})
    monkeypatch.setattr(git_repo_api, "_vcs_req", _fake_vcs)
    monkeypatch.setattr(git_repo_api, "_post_merge_verdict_comment",
                        lambda *a, **k: {"ok": True})
    monkeypatch.setattr(git_repo_api, "_merge_terminal_verdict", lambda *a, **k: "pass")
    monkeypatch.setattr(git_repo_api, "_pr_origin_task", lambda *a, **k: "")
    monkeypatch.setattr("src.api.merge_gate.run_merge_gate",
                        lambda *a, **k: {"decision": "passed"})
    monkeypatch.setattr("src.api.merge_gate.run_post_merge_gate",
                        lambda *a, **k: {"decision": "passed"})
    monkeypatch.setattr("src.api.merge_gate.record_gate_log", lambda *a, **k: None)
    monkeypatch.setattr(release_guard, "resolve_session_task_issue", lambda u: TASK)
    return calls


def _call_merge(body, user=None):
    try:
        return 200, git_repo_api.merge_pull(
            "o", "hello", PR, body, user or _user(), "gitcode")
    except HTTPException as exc:
        return exc.status_code, exc.detail


def test_merge_without_flag_returns_actionable_409(monkeypatch):
    _wire_merge(monkeypatch)
    status, detail = _call_merge(git_repo_api.PRMergeBody())
    assert status == 409
    assert detail["error_code"] == "ISSUE_ASSERT_MISMATCH"
    assert detail["reason"] == "related"
    assert detail["parameter"] == "allow_cross_issue"
    assert detail["required_role"]
    assert detail["next_step"]


def test_merge_with_flag_allows_audits_and_echoes(monkeypatch):
    conn = _audit_db(monkeypatch)
    calls = _wire_merge(monkeypatch)
    status, resp = _call_merge(git_repo_api.PRMergeBody(allow_cross_issue=True))
    assert status == 200, resp
    assert any(m == "PUT" and u.endswith("/merge") for m, u, _ in calls)
    assert resp["merged"] is True
    assert resp["cross_issue_override"] is True
    assert resp["cross_issue_targets"] == [LINKED]
    assert resp["cross_issue_audit"] == [{"target_issue": LINKED, "recorded": True}]
    rows = _rows(conn)
    assert len(rows) == 1
    assert rows[0][1:3] == (str(TASK), str(LINKED))
    assert "pulls merge" in rows[0][3]


def test_merge_with_flag_but_missing_linked_issue_is_409(monkeypatch):
    _wire_merge(monkeypatch, probe_missing=True)
    status, detail = _call_merge(git_repo_api.PRMergeBody(allow_cross_issue=True))
    assert status == 409
    assert "不存在" in detail["message"]
    assert detail["parameter"] == "allow_cross_issue"


def test_merge_with_flag_cross_repo_session_denied_with_role(monkeypatch):
    _wire_merge(monkeypatch, user=_user(repo_key="gitcode:o/other"))
    status, detail = _call_merge(
        git_repo_api.PRMergeBody(allow_cross_issue=True),
        user=_user(repo_key="gitcode:o/other"))
    assert status == 403
    assert detail["error_code"] == "CROSS_REPO_DENIED"
    assert detail["parameter"] == "allow_cross_issue"
    assert detail["required_role"]
    assert detail["next_step"]


def _wire_unlink(monkeypatch, *, origin="", head_ref=f"feat/issue-{TASK}",
                 issues=(LINKED,)):
    calls = []
    detail = {"number": PR, "issues": [{"number": n} for n in issues],
              "head": {"ref": head_ref}}

    def _fake_vcs(provider, method, url, token=None, payload=None, *a, **k):
        calls.append((method, url, payload))
        if method == "GET" and url.endswith(f"/pulls/{PR}"):
            return dict(detail)
        if method == "PATCH" and url.endswith(f"/pulls/{PR}"):
            return {"number": PR, "inner_issue_nums": (payload or {}).get("inner_issue_nums")}
        raise AssertionError(f"unexpected upstream call {method} {url}")

    monkeypatch.setattr(git_repo_api, "_vcs_req", _fake_vcs)
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(git_repo_api, "_pr_origin_task", lambda *a, **k: origin)
    monkeypatch.setattr(release_guard, "resolve_session_task_issue", lambda u: TASK)
    return calls


def _unlink_client(user=None):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: (user or _user())
    app.dependency_overrides[git_repo_api._provider] = lambda: "gitcode"
    return TestClient(app)


def test_session_token_controlled_unlink_allows_task_pr_and_audits(monkeypatch):
    conn = _audit_db(monkeypatch)
    calls = _wire_unlink(monkeypatch)
    client = _unlink_client()
    try:
        r = client.delete(f"/api/git-repo/o/hello/pulls/{PR}/issues/{LINKED}")
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["unlinked"] is True
    assert body["controlled_unlink"] is True
    assert body["cross_issue_audit"] == [{"target_issue": LINKED, "recorded": True}]
    assert any(m == "PATCH" for m, _, _ in calls)
    rows = _rows(conn)
    assert len(rows) == 1
    assert rows[0][1:3] == (str(TASK), str(LINKED))


def test_session_token_controlled_unlink_denies_foreign_pr(monkeypatch):
    calls = _wire_unlink(monkeypatch, origin="task:other", head_ref="main")
    client = _unlink_client()
    try:
        r = client.delete(f"/api/git-repo/o/hello/pulls/{PR}/issues/{LINKED}")
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "session_token_scope_denied"
    assert detail["parameter"]
    assert detail["required_role"]
    assert not any(m == "PATCH" for m, _, _ in calls)
