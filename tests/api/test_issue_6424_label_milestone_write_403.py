"""Issue #6424：会话 token 调 labels/milestones create 的 403 必须可操作。

上游对无标签/里程碑写权限的会话返回 403（如 `CH.00000403 apig token has not
permission`）。端点把这类业务权限 403 补成结构化返回：`required_permission` +
`upgrade_path` + `auth_type`，并保留原 `code` / `message` / `error_code`，使调用方
能直接换用户级凭据，而不是盲试。凭据失效类 403 的正确处置是刷新，不附升级指引。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

import src.api.git_repo_api as gra
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

_P = "gitcode"
_USER = {"auth_type": "session_token", "id": 7, "username": "bob", "agent_type": "coding"}
_APIG_TEXT = "CH.00000403 apig token has not permission"
_DENIED_TEXT = "Forbidden: you do not have permission to modify labels of this repository"
_MILESTONE_DENIED_TEXT = "Forbidden: you do not have permission to modify milestones of this repository"


def _wire_failure(monkeypatch, message, status=403):
    mod = gra._provider_module(_P)
    calls = []

    def _req(method, url, token, body=None):
        calls.append({"method": method, "url": url, "body": body})
        raise UpstreamAPIError(method, url, status, message, provider="GitCode")

    monkeypatch.setattr(mod, "request", _req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    return calls


def _wire_success(monkeypatch, post_resp):
    mod = gra._provider_module(_P)
    calls = []

    def _req(method, url, token, body=None):
        calls.append({"method": method, "url": url, "body": body})
        return post_resp

    monkeypatch.setattr(mod, "request", _req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    return calls


def test_create_label_403_has_required_permission_and_upgrade_path(monkeypatch):
    _wire_failure(monkeypatch, _APIG_TEXT)
    with pytest.raises(HTTPException) as ei:
        gra.create_label("grape-dev", "grape",
                         gra.LabelCreateBody(name="bug", color="d73a4a"),
                         user=_USER, p=_P)
    exc = ei.value
    assert exc.status_code == 403, "上游状态码必须原样透传"
    assert exc.detail["code"] == 403
    assert _APIG_TEXT in exc.detail["message"], "上游 message 仍是主体"
    assert exc.detail["required_permission"] == gra.CAP_LABELS_WRITE
    assert "GRAPE_CLI_MODE=USER" in exc.detail["upgrade_path"]
    assert exc.detail["auth_type"] == "session_token"


def test_create_milestone_403_has_required_permission_and_upgrade_path(monkeypatch):
    _wire_failure(monkeypatch, _MILESTONE_DENIED_TEXT)
    with pytest.raises(HTTPException) as ei:
        gra.create_milestone("grape-dev", "grape",
                             gra.MilestoneCreateBody(title="v1.0", due_on="2026-12-20"),
                             user=_USER, p=_P)
    exc = ei.value
    assert exc.status_code == 403
    assert _MILESTONE_DENIED_TEXT in exc.detail["message"]
    assert exc.detail["error_code"] == "REPO_WRITE_PERMISSION_REQUIRED"
    assert "维护者" in exc.detail["message"], "附可执行提示"
    assert exc.detail["required_permission"] == gra.CAP_MILESTONES_WRITE
    assert "GRAPE_CLI_MODE=USER" in exc.detail["upgrade_path"]
    assert exc.detail["auth_type"] == "session_token"


def test_update_milestone_403_has_required_permission_and_upgrade_path(monkeypatch):
    """PR #3462 审查 CS1-11：update（PATCH）与 create 同口径补结构化 403。"""
    _wire_failure(monkeypatch, _MILESTONE_DENIED_TEXT)
    with pytest.raises(HTTPException) as ei:
        gra.update_milestone("grape-dev", "grape", 3,
                             gra.MilestoneUpdateBody(title="v1.0", due_on="2026-12-20"),
                             user=_USER, p=_P)
    exc = ei.value
    assert exc.status_code == 403, "上游状态码必须原样透传"
    assert _MILESTONE_DENIED_TEXT in exc.detail["message"]
    assert exc.detail["required_permission"] == gra.CAP_MILESTONES_WRITE
    assert "GRAPE_CLI_MODE=USER" in exc.detail["upgrade_path"]
    assert exc.detail["auth_type"] == "session_token"


def test_milestone_create_403_apig_keeps_error_code_with_upgrade(monkeypatch):
    _wire_failure(monkeypatch, _APIG_TEXT)
    with pytest.raises(HTTPException) as ei:
        gra.create_milestone("grape-dev", "grape",
                             gra.MilestoneCreateBody(title="v1.0", due_on="2026-12-20"),
                             user=_USER, p=_P)
    exc = ei.value
    assert exc.detail["error_code"] == "CREDENTIAL_TYPE_UNSUPPORTED"
    assert exc.detail["required_permission"] == gra.CAP_MILESTONES_WRITE
    assert exc.detail["upgrade_path"]


def test_write_403_token_expired_has_no_upgrade_path(monkeypatch):
    """凭据失效类 403 的正确处置是刷新，不附换凭据级别的升级指引。"""
    _wire_failure(monkeypatch, "token expired, please refresh")
    with pytest.raises(HTTPException) as ei:
        gra.create_label("grape-dev", "grape",
                         gra.LabelCreateBody(name="bug", color="d73a4a"),
                         user=_USER, p=_P)
    exc = ei.value
    assert exc.status_code == 403
    assert "upgrade_path" not in exc.detail
    assert "required_permission" not in exc.detail


def test_create_label_success_path_unchanged(monkeypatch):
    _wire_success(monkeypatch, {"id": 11, "name": "bug", "color": "#d73a4a"})
    resp = gra.create_label("grape-dev", "grape",
                            gra.LabelCreateBody(name="bug", color="d73a4a"),
                            user=_USER, p=_P)
    assert resp["name"] == "bug"


def test_create_milestone_success_path_unchanged(monkeypatch):
    _wire_success(monkeypatch, {"id": 234, "number": 9001, "title": "v1.0",
                                "due_on": "2026-12-20", "state": "open"})
    resp = gra.create_milestone("grape-dev", "grape",
                                gra.MilestoneCreateBody(title="v1.0", due_on="2026-12-20"),
                                user=_USER, p=_P)
    assert resp["title"] == "v1.0"
    assert resp["id"] == 234


def _request(method, path):
    from starlette.requests import Request
    return Request({"type": "http", "method": method, "path": path,
                    "raw_path": path.encode(), "query_string": b"",
                    "headers": [], "scheme": "http", "server": ("test", 80)})


@pytest.mark.parametrize(("method", "path", "capability"), [
    ("POST", "/api/git-repo/grape-dev/grape/labels", gra.CAP_LABELS_WRITE),
    ("POST", "/api/git-repo/grape-dev/grape/milestones", gra.CAP_MILESTONES_WRITE),
    ("PATCH", "/api/git-repo/grape-dev/grape/milestones/1", gra.CAP_MILESTONES_WRITE),
])
def test_session_token_governance_403_is_structured(method, path, capability):
    """会话 token 在治理门被拒的标签/里程碑写，必须带缺失权限 + 升级路径 + 身份类型。"""
    with pytest.raises(HTTPException) as ei:
        gra._deny_takeover_mutations(_request(method, path), dict(_USER))
    exc = ei.value
    assert exc.status_code == 403
    assert exc.detail["required_permission"] == capability
    assert "GRAPE_CLI_MODE=USER" in exc.detail["upgrade_path"]
    assert exc.detail["auth_type"] == "session_token"


def test_session_token_governance_403_other_mutations_keep_shape():
    """非标签/里程碑写（如合入）仍用原拒绝形状，不附标签/里程碑升级指引。"""
    with pytest.raises(HTTPException) as ei:
        gra._deny_takeover_mutations(
            _request("DELETE", "/api/git-repo/grape-dev/grape/issues/1/comments/1"), dict(_USER))
    assert "required_permission" not in ei.value.detail