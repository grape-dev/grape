"""端到端全 AI：agent 治理写动作放行后的端点侧约束（安全 owner 裁决放行）。

权限表只登记动作（auth_caps.SCOPES）；本文件锁端点侧的三条硬约束：
1. Issue 正文只允许追加，改写/删改 403（防止覆盖用户原文）；
2. PATCH 不能改 state（关闭走专用端点，reopen 仍需用户级凭据）；
3. 关闭/合并都要求目标绑定本任务，且同一任务不得合并自己创建的 PR。

策略级矩阵与 403 形状的用例在 test_tko_governance_deny.py，本文件只覆盖新增守卫。
"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_agent_governance_open.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import src.api.git_repo_api as gra
from src.api.main import app
from src.api.db_setup import init_database

init_database()
_client = TestClient(app)

_SESSION_USER = {
    "id": "u-worker",
    "username": "worker",
    "auth_type": "session_token",
    "session_key": "task:t-open",
    "repo_key": "gitcode:example-user/demo",
    "agent_type": "vod",
}


def _override_session():
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: dict(_SESSION_USER)
    app.dependency_overrides[gra._provider] = lambda: "gitcode"


class TestIssueBodyAppendOnly:
    def test_append_is_allowed(self):
        gra._agent_issue_body_append_only("user report\n", "user report\n\nspec added")

    def test_rewrite_is_denied(self):
        with pytest.raises(HTTPException) as ei:
            gra._agent_issue_body_append_only("user report", "totally different text")
        assert ei.value.status_code == 403
        assert ei.value.detail["error_code"] == "issue_body_append_only"

    def test_truncation_is_denied(self):
        with pytest.raises(HTTPException) as ei:
            gra._agent_issue_body_append_only("line1\nline2", "line1")
        assert ei.value.detail["error_code"] == "issue_body_append_only"

    def test_crlf_and_trailing_space_normalized(self):
        gra._agent_issue_body_append_only("body\r\ntail", "body\r\ntail\nadded")


class TestIssuePatchStateDenied:
    def test_agent_state_patch_returns_403(self, monkeypatch):
        _override_session()
        monkeypatch.setattr(gra, "_capability_guard", lambda *a, **k: None)
        monkeypatch.setattr(gra, "_release_guard_reject", lambda *a, **k: None)
        try:
            r = _client.patch("/api/git-repo/example-user/demo/issues/1",
                              json={"state": "reopen"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "issue_state_denied"


class TestIssuePatchBodyAppend:
    def test_readback_failure_is_rejected(self, monkeypatch):
        _override_session()
        monkeypatch.setattr(gra, "_capability_guard", lambda *a, **k: None)
        monkeypatch.setattr(gra, "_release_guard_reject", lambda *a, **k: None)
        monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "BOT")
        monkeypatch.setattr(gra, "_vcs_req", lambda *a, **k: {})
        try:
            r = _client.patch("/api/git-repo/example-user/demo/issues/3",
                              json={"body": "append-only attempt"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "issue_body_readback_required"

    def test_append_to_current_body_is_allowed_past_guard(self, monkeypatch):
        _override_session()
        monkeypatch.setattr(gra, "_capability_guard", lambda *a, **k: None)
        monkeypatch.setattr(gra, "_release_guard_reject", lambda *a, **k: None)
        monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "BOT")

        def _fake_vcs(method, url, token=None, payload=None, *a, **k):
            if method == "GET":
                return {"number": 3, "title": "t", "body": "orig"}
            return {"number": 3, "title": "t", "body": "orig\n\nadded"}

        monkeypatch.setattr(gra, "_vcs_req", _fake_vcs)
        monkeypatch.setattr(gra, "_normalize_issue_milestone", lambda resp: resp)
        try:
            r = _client.patch("/api/git-repo/example-user/demo/issues/3",
                              json={"body": "orig\n\nadded"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 200, r.text


class TestCloseBinding:
    def test_close_goes_through_release_guard_and_succeeds(self, monkeypatch):
        _override_session()
        seen = []

        def _fake_guard(user, **kwargs):
            seen.append(kwargs)

        monkeypatch.setattr(gra, "_capability_guard", lambda *a, **k: None)
        monkeypatch.setattr(gra, "_release_guard_reject", _fake_guard)
        monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "BOT")

        class _Client:
            def __init__(self, *a, **k):
                pass

            def close_issue(self, number):
                return {"number": number, "state": "close"}

        import src.domains.runtime.vcs.api_client as _ac
        monkeypatch.setattr(_ac, "VcsApiClient", _Client)
        try:
            r = _client.post("/api/git-repo/example-user/demo/issues/7/close")
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 200, r.text
        assert seen and str(seen[0].get("target_issue")) == "7"

    def test_close_blocked_when_binding_rejects(self, monkeypatch):
        _override_session()

        def _deny(*a, **k):
            raise HTTPException(status_code=409, detail={"code": 409,
                                                        "message": "target mismatch"})

        monkeypatch.setattr(gra, "_capability_guard", lambda *a, **k: None)
        monkeypatch.setattr(gra, "_release_guard_reject", _deny)
        try:
            r = _client.post("/api/git-repo/example-user/demo/issues/9/close")
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 409


class TestMergeBinding:
    def test_self_merge_helper_shape(self):
        exc = gra._agent_self_merge_denied(12)
        assert exc.status_code == 403
        assert exc.detail["error_code"] == "agent_self_merge_denied"

    def test_linked_issue_nums_prefers_explicit_issues(self):
        nums = gra._pr_linked_issue_nums({"issues": [{"number": 3}, {"number": 4}],
                                          "body": "see #9"})
        assert nums == [3, 4]

    def test_linked_issue_nums_falls_back_to_body(self):
        nums = gra._pr_linked_issue_nums({"issues": [], "body": "Closes #9"})
        assert 9 in nums

    def test_origin_task_empty_when_absent(self):
        assert gra._pr_origin_task("gitcode", "example-user", "demo", 987654) == ""


class TestIssueCreateAllowlist:
    """2026-12-03：会话 token 建 Issue 动作登记（此前一律 403，只能人工建单）。"""

    def test_session_token_can_create_issue(self):
        assert gra._takeover_mutation_allowed(
            "POST", "/example-user/demo/issues", dict(_SESSION_USER)) is True

    def test_repo_label_create_still_denied(self):
        # 建仓库标签属仓库管理动作，不随建 Issue 一起放开。
        assert gra._takeover_mutation_allowed(
            "POST", "/example-user/demo/labels", dict(_SESSION_USER)) is False

    def test_issue_list_post_is_not_issue_create(self):
        # 只有 /issues 尾段是建单；/issues/{n}/xxx 不因这条规则被放宽。
        assert gra._takeover_mutation_allowed(
            "POST", "/example-user/demo/issues/7/reopen", dict(_SESSION_USER)) is False