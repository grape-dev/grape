"""P0-2：tko_ 治理动作默认拒绝（架构评审 deny 表）。

策略是「所有 mutating 默认 403，只 allowlist 建 PR/建 issue/评论」；本文件同时锁：
1. 纯策略矩阵（防止后续新增 mutating 路由被漏放行）；
2. 端点级 403（确认 router 依赖真的挂上了，而不是只测函数）。
"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_tko_governance_deny.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import src.api.git_repo_api as gra
from src.api.main import app
from src.api.db_setup import init_database

init_database()
_client = TestClient(app)

_TAKEOVER_USER = {
    "id": "u-demo",
    "username": "demo",
    "auth_type": "takeover",
    "session_key": "takeover:t-demo",
    "repo_key": "gitcode:example-user/demo",
    "agent_type": "coding",
}

_SESSION_USER = {
    "id": "u-worker",
    "username": "worker",
    "auth_type": "session_token",
    "session_key": "task:t-demo",
    "repo_key": "gitcode:example-user/demo",
    "agent_type": "coding",
}


@pytest.mark.parametrize("method,path", [
    ("PUT", "/api/git-repo/example-user/demo/pulls/1/merge"),
    ("PATCH", "/api/git-repo/example-user/demo/pulls/1"),
    ("POST", "/api/git-repo/example-user/demo/issues/1/close"),
    ("PATCH", "/api/git-repo/example-user/demo/issues/1"),
    ("DELETE", "/api/git-repo/example-user/demo/issues/1/comments/1"),
    ("DELETE", "/api/git-repo/example-user/demo/pulls/1/comments/1"),
    ("POST", "/api/git-repo/example-user/demo/issues"),
    ("POST", "/api/git-repo/example-user/demo/issues/1/artifacts/clean"),
    ("DELETE", "/api/git-repo/example-user/demo/pulls/1/issues/1"),
    ("POST", "/api/git-repo/example-user/demo/labels"),
    ("PATCH", "/api/git-repo/example-user/demo/milestones/1"),
])
def test_takeover_governance_mutations_denied(method, path):
    # takeover token 只登记了「建 PR/评论」；治理写动作在 tko_ 上继续默认拒绝。
    assert gra._takeover_mutation_allowed(method, path, dict(_TAKEOVER_USER)) is False


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/git-repo/example-user/demo/issues/1"),
    ("GET", "/api/git-repo/example-user/demo/pulls/1/files"),
    ("POST", "/api/git-repo/example-user/demo/pulls"),
    ("POST", "/api/git-repo/example-user/demo/pulls/1/comments"),
    ("PATCH", "/api/git-repo/example-user/demo/pulls/1/comments/1"),
    ("POST", "/api/git-repo/example-user/demo/issues/1/comments"),
    ("PATCH", "/api/git-repo/example-user/demo/issues/1/comments/1"),
])
def test_takeover_work_mutations_allowed(method, path):
    assert gra._takeover_mutation_allowed(method, path, dict(_TAKEOVER_USER)) is True


@pytest.mark.parametrize("method,path", [
    ("PUT", "/api/git-repo/example-user/demo/pulls/1/merge"),
    ("POST", "/api/git-repo/example-user/demo/issues/1/close"),
    ("PATCH", "/api/git-repo/example-user/demo/issues/1"),
    ("PATCH", "/api/git-repo/example-user/demo/pulls/1"),
])
def test_session_token_governance_actions_allowed_by_scope(method, path):
    """tk_ 登记了这些动作，端点侧再绑目标/门禁或字段白名单（Issue #6025 pulls update）。"""
    assert gra._takeover_mutation_allowed(method, path, dict(_SESSION_USER)) is True


def test_takeover_merge_endpoint_returns_403():
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: dict(_TAKEOVER_USER)
    app.dependency_overrides[gra._provider] = lambda: "gitcode"
    try:
        r = _client.put("/api/git-repo/example-user/demo/pulls/1/merge", json={"merge_method": "merge"})
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 403, r.text
    detail = r.json().get("detail") or {}
    assert detail.get("error_code") == "takeover_governance_denied"


def _req(method, path):
    from starlette.requests import Request
    return Request({"type": "http", "method": method, "path": path,
                    "raw_path": path.encode(), "query_string": b"",
                    "headers": [], "scheme": "http", "server": ("test", 80)})


def test_read_does_not_emit_write_audit(monkeypatch):
    calls = []
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a: calls.append(a[2]))
    gra._deny_takeover_mutations(_req("GET", "/api/git-repo/example-user/demo/issues"),
                                 dict(_TAKEOVER_USER))
    assert calls == []


def test_allowed_write_emits_one_audit(monkeypatch):
    calls = []
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a: calls.append(a[2]))
    gra._deny_takeover_mutations(_req("POST", "/api/git-repo/example-user/demo/pulls"),
                                 dict(_TAKEOVER_USER))
    assert calls == ["allowed"]


def test_finish_pending_blocks_allowed_write(monkeypatch):
    calls = []
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a: calls.append(a[2]))
    monkeypatch.setattr("src.domains.runtime.public.takeover_finish_requested_any",
                        lambda _task: True)
    with pytest.raises(HTTPException) as ei:
        gra._deny_takeover_mutations(_req("POST", "/api/git-repo/example-user/demo/pulls"),
                                     dict(_TAKEOVER_USER))
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "takeover_finish_pending_read_only"
    assert calls == ["denied_finish_pending"]


def test_non_takeover_is_not_blocked_by_governance_guard():
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: {
        "id": "u-jwt", "auth_type": "jwt", "username": "demo"}
    app.dependency_overrides[gra._provider] = lambda: "gitcode"
    # 只验证 guard 不因 auth_type=jwt 拒绝；端点本身的凭据/上游错误不在本用例范围。
    from starlette.requests import Request
    req = Request({"type": "http", "method": "PUT",
                   "path": "/api/git-repo/example-user/demo/pulls/1/merge",
                   "headers": []})
    gra._deny_takeover_mutations(req, {"auth_type": "jwt"})
    app.dependency_overrides.clear()


def test_session_token_merge_endpoint_denies_self_merge(monkeypatch):
    """放行后的关键约束：同一任务不得合并自己创建的 PR（禁止自审自合）。"""
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: dict(_SESSION_USER)
    app.dependency_overrides[gra._provider] = lambda: "gitcode"
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "BOT")
    monkeypatch.setattr(gra, "_release_guard_reject", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_fetch_pull_detail", lambda *a, **k: {"issues": [{"number": 1}]})
    monkeypatch.setattr(gra, "_pr_origin_task", lambda *a, **k: str(_SESSION_USER["session_key"]))
    try:
        r = _client.put(
            "/api/git-repo/example-user/demo/pulls/1/merge",
            json={"merge_method": "merge"},
        )
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "agent_self_merge_denied"


def test_session_token_work_mutations_are_allowed(monkeypatch):
    calls = []
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a: calls.append(a[2]))
    gra._deny_takeover_mutations(
        _req("POST", "/api/git-repo/example-user/demo/pulls"),
        dict(_SESSION_USER),
    )
    assert calls == ["allowed"]


def test_session_token_delete_comment_is_still_denied(monkeypatch):
    """不可逆动作（删评论/清 artifacts）对 agent 仍默认拒绝。"""
    calls = []
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a: calls.append(a[2]))
    with pytest.raises(HTTPException) as ei:
        gra._deny_takeover_mutations(
            _req("DELETE", "/api/git-repo/example-user/demo/pulls/1/comments/1"),
            dict(_SESSION_USER),
        )
    assert ei.value.status_code == 403
    assert calls == ["denied"]


def test_governance_denied_detail_is_actionable_for_issue_metadata():
    """Issue #5307：403 文案必须点名 Issue 元数据/里程碑写，并给出降级路径。"""
    detail = gra._governance_denied_detail()
    assert detail["error_code"] == "takeover_governance_denied"
    assert "labels/assignee/milestone_id" in detail["denied_writes"]
    assert "里程碑创建/更新" in detail["denied_writes"]
    assert "grape git-repo milestones" in detail["degradation"]
    assert "评论建议" in detail["degradation"]
    assert "grape_" in detail["message"]


@pytest.mark.parametrize("method,path,body", [
    ("PATCH", "/api/git-repo/example-user/demo/issues/1",
     {"labels": "bug,P1", "assignee": "grape_bot"}),
    ("PATCH", "/api/git-repo/example-user/demo/issues/1", {"milestone_id": 3}),
    ("POST", "/api/git-repo/example-user/demo/milestones", {"title": "v1.0"}),
])
def test_session_token_issue_metadata_writes_return_actionable_403(method, path, body):
    """Issue #5307：会话 token 的 labels/assignee/milestone 与里程碑创建稳定 403。"""
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: dict(_SESSION_USER)
    app.dependency_overrides[gra._provider] = lambda: "gitcode"
    try:
        r = _client.request(method, path, json=body)
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "takeover_governance_denied"
    assert "grape git-repo milestones" in detail["degradation"]


def test_user_merge_resolves_user_token(monkeypatch):
    """人合入通道：USER_SCOPE 用本人 token，不回落 bot token。"""
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.user_token",
        lambda username, user_id: "USER_TOKEN_1",
    )
    tok = gra._repo_token(
        "example-user", "demo",
        {"id": "u-1", "username": "demo", "auth_type": "jwt"},
        "gitcode",
    )
    assert str(tok) == "USER_TOKEN_1"


def test_takeover_git_uses_user_token_not_bot(monkeypatch):
    """S-3：tko_ 的 Git 传输用本人 token，bot PAT 不参与。"""
    monkeypatch.setattr(gra, "_tk_session_status", lambda _sid: "active")
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.user_token",
        lambda username, user_id: "USER_TOKEN_TKO",
    )
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.bot_token",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("bot token must not be used")),
    )
    tok = gra._repo_token("example-user", "demo", dict(_TAKEOVER_USER), "gitcode")
    assert str(tok) == "USER_TOKEN_TKO"


def test_takeover_without_user_token_fails_closed(monkeypatch):
    monkeypatch.setattr(gra, "_tk_session_status", lambda _sid: "active")
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.user_token",
        lambda username, user_id: "",
    )
    with pytest.raises(HTTPException) as ei:
        gra._repo_token("example-user", "demo", dict(_TAKEOVER_USER), "gitcode")
    assert ei.value.status_code == 424
    assert ei.value.detail["error_code"] == "TAKEOVER_USER_TOKEN_REQUIRED"

def test_worker_session_prefers_bot_token(monkeypatch):
    """回退后行为：自主 worker 会话先用 bot PAT（含审计），不先取本人 token。"""
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.bot_token",
        lambda *_a, **_k: "BOT_TOKEN_1",
    )
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.user_token",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("user token must not be preferred over bot")),
    )
    tok = gra._repo_token("example-user", "demo", dict(_SESSION_USER), "gitcode")
    assert str(tok) == "BOT_TOKEN_1"


def test_worker_session_falls_back_to_user_token_without_bot(monkeypatch):
    """回退后行为：bot PAT 取不到时才回落到任务用户本人 token，不 fail-closed。"""
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.bot_token",
        lambda *_a, **_k: "",
    )
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.user_token",
        lambda *_a, **_k: "USER_TOKEN_TK",
    )
    tok = gra._repo_token("example-user", "demo", dict(_SESSION_USER), "gitcode")
    assert str(tok) == "USER_TOKEN_TK"
