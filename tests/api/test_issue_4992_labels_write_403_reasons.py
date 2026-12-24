from __future__ import annotations

import pytest
from fastapi import HTTPException

import src.api.git_repo_api as gra
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

_P = "gitcode"
_USER = {"auth_type": "session_token", "id": 7, "username": "bob", "agent_type": "coding"}

_APIG_TEXT = "CH.00000403 apig token has not permission"
_DENIED_TEXT = "Forbidden: you do not have permission to modify labels of this repository"


def _wire_failure(monkeypatch, message, status=403):
    mod = gra._provider_module(_P)
    calls = []

    def _req(method, url, token, body=None):
        calls.append({"method": method, "url": url, "body": body})
        if method == "GET":
            return {"title": "issue title", "milestone": None}
        raise UpstreamAPIError(method, url, status, message, provider="GitCode")

    monkeypatch.setattr(mod, "request", _req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    return calls


def _wire_success(monkeypatch):
    mod = gra._provider_module(_P)
    calls = []

    def _req(method, url, token, body=None):
        calls.append({"method": method, "url": url, "body": body})
        if method == "GET" and url.split("?")[0].endswith("/milestones"):
            return [{"id": 3, "number": 850012, "title": "v1.0", "state": "open"}]
        if method == "GET":
            return {"title": "issue title", "body": "", "milestone": {"number": 850012}}
        return {"number": 640, "title": "issue title", "state": "open",
                "milestone": {"number": 850012}}

    monkeypatch.setattr(mod, "request", _req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    return calls


def _patches(calls):
    return [c for c in calls if c["method"] == "PATCH"]



@pytest.mark.parametrize(("method", "url", "body", "expected"), [
    ("POST", "https://api.gitcode.com/api/v5/repos/a/b/labels", {"name": "bug"}, True),
    ("POST", "https://api.gitcode.com/api/v5/projects/1/labels/", {"name": "bug"}, True),
    ("GET", "https://api.gitcode.com/api/v5/repos/a/b/labels", None, False),
    ("PATCH", "https://api.gitcode.com/api/v5/repos/a/issues/640", {"labels": "bug"}, True),
    ("PATCH", "https://api.gitcode.com/api/v5/repos/a/b/issues/640/", {"labels": ["bug"]}, True),
    ("PATCH", "https://api.gitcode.com/api/v5/repos/a/issues/640", {"labels": ""}, False),
    ("PATCH", "https://api.gitcode.com/api/v5/repos/a/issues/640", {"labels": []}, False),
    ("PATCH", "https://api.gitcode.com/api/v5/repos/a/issues/640", {"body": "x"}, False),
    ("PATCH", "https://api.gitcode.com/api/v5/repos/a/b/pulls/77", {"labels": "bug"}, True),
    ("PATCH", "https://api.gitcode.com/api/v5/repos/a/b/pulls/77/", {"labels": ["bug"]}, True),
    ("PATCH", "https://api.gitcode.com/api/v5/repos/a/b/pulls/77", {"labels": ""}, False),
    ("PATCH", "https://api.gitcode.com/api/v5/repos/a/b/pulls/77", {"labels": []}, False),
    ("PATCH", "https://api.gitcode.com/api/v5/repos/a/b/pulls/77", {"state": "closed"}, False),
    ("PATCH", "https://api.gitcode.com/api/v5/repos/a/b/pulls/77", {"title": "x", "body": "y"}, False),
    ("POST", "https://api.gitcode.com/api/v5/repos/a/b/issues/640/comments",
     {"body": "hi"}, False),
])
def test_labels_write_detection(method, url, body, expected):
    assert gra._is_labels_write(method, url, body) is expected



def test_create_label_403_apig_is_credential_type_unsupported(monkeypatch):
    _wire_failure(monkeypatch, _APIG_TEXT)
    with pytest.raises(HTTPException) as ei:
        gra.create_label("grape-dev", "grape", gra.LabelCreateBody(name="bug", color="d73a4a"),
                         user=_USER, p=_P)
    exc = ei.value
    assert exc.status_code == 403, "上游状态码必须原样透传（#549/#558 契约）"
    assert exc.detail["code"] == 403
    assert exc.detail["error_code"] == "CREDENTIAL_TYPE_UNSUPPORTED"
    assert _APIG_TEXT in exc.detail["message"], "上游 message 仍原样透传"


def test_update_issue_with_labels_403_apig_is_credential_type_unsupported(monkeypatch):
    _wire_failure(monkeypatch, _APIG_TEXT)
    with pytest.raises(HTTPException) as ei:
        gra.update_issue("grape-dev", "grape", 640, gra.IssueUpdateBody(labels=["bug"]),
                         user=_USER, p=_P)
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "CREDENTIAL_TYPE_UNSUPPORTED"



def test_create_label_403_identity_denied_requires_repo_write_permission(monkeypatch):
    _wire_failure(monkeypatch, _DENIED_TEXT)
    with pytest.raises(HTTPException) as ei:
        gra.create_label("grape-dev", "grape", gra.LabelCreateBody(name="bug", color="d73a4a"),
                         user=_USER, p=_P)
    exc = ei.value
    assert exc.status_code == 403
    assert exc.detail["error_code"] == "REPO_WRITE_PERMISSION_REQUIRED"
    assert _DENIED_TEXT in exc.detail["message"], "上游 message 仍是主体（不替换）"
    assert "维护者" in exc.detail["message"], "需附可行动提示（维护者在仓库设置中授权）"
    assert "转人工" in exc.detail["message"], "需附降级路径（一次失败即转人工）"


def test_update_issue_with_labels_403_identity_denied_requires_repo_write_permission(monkeypatch):
    _wire_failure(monkeypatch, _DENIED_TEXT)
    with pytest.raises(HTTPException) as ei:
        gra.update_issue("grape-dev", "grape", 640, gra.IssueUpdateBody(labels=["bug"]),
                         user=_USER, p=_P)
    assert ei.value.detail["error_code"] == "REPO_WRITE_PERMISSION_REQUIRED"
    assert "维护者" in ei.value.detail["message"]



def test_labels_write_403_unclassified_message_falls_back(monkeypatch):
    _wire_failure(monkeypatch, "upstream gateway rejected the request")
    with pytest.raises(HTTPException) as ei:
        gra.create_label("grape-dev", "grape", gra.LabelCreateBody(name="bug", color="d73a4a"),
                         user=_USER, p=_P)
    assert ei.value.detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"


def test_labels_write_403_credential_expired_falls_back(monkeypatch):
    _wire_failure(monkeypatch, "token expired, please refresh")
    with pytest.raises(HTTPException) as ei:
        gra.create_label("grape-dev", "grape", gra.LabelCreateBody(name="bug", color="d73a4a"),
                         user=_USER, p=_P)
    assert ei.value.detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"


def test_labels_write_403_bare_apig_substring_not_credential_class(monkeypatch):
    _wire_failure(monkeypatch, "apig request rejected by policy")
    with pytest.raises(HTTPException) as ei:
        gra.create_label("grape-dev", "grape", gra.LabelCreateBody(name="bug", color="d73a4a"),
                         user=_USER, p=_P)
    assert ei.value.detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"


def test_non_labels_write_403_keeps_token_permission_insufficient(monkeypatch):
    _wire_failure(monkeypatch, _DENIED_TEXT)
    with pytest.raises(HTTPException) as ei:
        gra.update_issue("grape-dev", "grape", 640, gra.IssueUpdateBody(assignee="bob"),
                         user=_USER, p=_P)
    exc = ei.value
    assert exc.status_code == 403
    assert exc.detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"
    assert _DENIED_TEXT in exc.detail["message"]
    assert "维护者" not in exc.detail["message"], "非 labels 路径不追加 labels 提示"


def test_labels_write_401_keeps_token_permission_insufficient(monkeypatch):
    _wire_failure(monkeypatch, "token expired", status=401)
    with pytest.raises(HTTPException) as ei:
        gra.create_label("grape-dev", "grape", gra.LabelCreateBody(name="bug", color="d73a4a"),
                         user=_USER, p=_P)
    assert ei.value.status_code == 401
    assert ei.value.detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"



def test_update_issue_body_only_without_labels_succeeds(monkeypatch):
    calls = _wire_success(monkeypatch)
    resp = gra.update_issue("grape-dev", "grape", 640, gra.IssueUpdateBody(body="新正文"),
                            user=_USER, p=_P)
    assert isinstance(resp, dict) and resp.get("number") == 640
    payload = _patches(calls)[0]["body"]
    assert "labels" not in payload, "未传 labels 不得凭空补字段"
    assert "新正文" in payload["body"]


def test_update_issue_assignee_only_without_labels_succeeds(monkeypatch):
    calls = _wire_success(monkeypatch)
    gra.update_issue("grape-dev", "grape", 640, gra.IssueUpdateBody(assignee="bob"),
                     user=_USER, p=_P)
    payload = _patches(calls)[0]["body"]
    assert "labels" not in payload
    assert payload.get("assignee") == "bob"


def test_update_issue_milestone_without_labels_succeeds(monkeypatch):
    calls = _wire_success(monkeypatch)
    resp = gra.update_issue("grape-dev", "grape", 640, gra.IssueUpdateBody(milestone_id=850012),
                            user=_USER, p=_P)
    payload = _patches(calls)[0]["body"]
    assert "labels" not in payload
    assert payload.get("milestone") == 850012
    assert resp["milestone"] == {"number": 850012}


def test_update_issue_with_labels_success_keeps_labels_payload(monkeypatch):
    calls = _wire_success(monkeypatch)
    gra.update_issue("grape-dev", "grape", 640, gra.IssueUpdateBody(labels=["bug","P1"]),
                     user=_USER, p=_P)
    payload = _patches(calls)[0]["body"]
    assert payload.get("labels") == "bug,P1", f"gitcode labels 通道为逗号字符串：{payload}"



def test_update_pull_with_labels_denied_before_upstream(monkeypatch):
    calls = _wire_failure(monkeypatch, _DENIED_TEXT)
    monkeypatch.setattr(gra, "_pr_labels_via_issues", lambda p: False)
    with pytest.raises(HTTPException) as ei:
        gra.update_pull("grape-dev", "grape", 77, gra.PRUpdateBody(labels="bug"),
                        user=_USER, p=_P)
    exc = ei.value
    assert exc.status_code == 403
    assert exc.detail["error_code"] == "session_token_scope_denied"
    assert exc.detail["required_credential"] == "user_level"
    assert _patches(calls) == [], "会话 token 无 PR 标签写权限，不得发起上游 PATCH"


_USER_LEVEL = {"auth_type": "api_key", "id": 7, "username": "bob"}


def test_update_pull_with_labels_403_repo_write_permission_on_user_level(monkeypatch):
    calls = _wire_failure(monkeypatch, _DENIED_TEXT)
    monkeypatch.setattr(gra, "_pr_labels_via_issues", lambda p: False)
    with pytest.raises(HTTPException) as ei:
        gra.update_pull("grape-dev", "grape", 77, gra.PRUpdateBody(labels="bug"),
                        user=_USER_LEVEL, p=_P)
    exc = ei.value
    assert exc.status_code == 403
    assert exc.detail["error_code"] == "REPO_WRITE_PERMISSION_REQUIRED"
    assert _DENIED_TEXT in exc.detail["message"], "上游 message 仍是主体（不替换）"
    assert "维护者" in exc.detail["message"], "需附可行动提示"
    pulls = [c for c in _patches(calls) if c["url"].split("?")[0].rstrip("/").endswith("/pulls/77")]
    assert pulls and pulls[0]["body"].get("labels") == "bug", "GitCode 通道 labels 进 PATCH /pulls"


def test_update_pull_state_only_403_keeps_token_permission_insufficient(monkeypatch):
    _wire_failure(monkeypatch, _DENIED_TEXT)
    monkeypatch.setattr(gra, "_pr_labels_via_issues", lambda p: False)
    with pytest.raises(HTTPException) as ei:
        gra.update_pull("grape-dev", "grape", 77, gra.PRUpdateBody(state="closed"),
                        user=_USER, p=_P)
    exc = ei.value
    assert exc.detail["error_code"] == "session_token_scope_denied"
    assert "维护者" not in exc.detail["message"], "非 labels 路径不追加 labels 提示"
