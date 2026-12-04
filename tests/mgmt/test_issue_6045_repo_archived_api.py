"""Issue #6045：git-repo 代理层归档错误归一。"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

import src.api.git_repo_api as api
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

PUSH_403 = (
    "remote: <CH.00905403> Push failed, this project has archived "
    "(request-id HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj)"
)


class _FakeProvider:
    def __init__(self, exc):
        self._exc = exc

    def request(self, method, url, token, body=None):
        raise self._exc


def _install(monkeypatch, exc):
    monkeypatch.setattr(api, "_provider_module", lambda p: _FakeProvider(exc))
    monkeypatch.setattr(api, "_log_upstream_failure", lambda *a, **k: None)
    monkeypatch.setattr(api, "_repo_404_note", lambda *a, **k: None)
    monkeypatch.setattr(api, "_observe_archived", lambda *a, **k: None)


def test_upstream_error_keeps_request_id():
    e = UpstreamAPIError("POST", "https://gitcode.com/x", 403, PUSH_403)
    assert e.request_id == "HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj"


def test_archived_403_normalized_to_repo_archived(monkeypatch):
    _install(monkeypatch, UpstreamAPIError("POST", "https://gitcode.com/x", 403, PUSH_403))
    with pytest.raises(HTTPException) as ei:
        api._vcs_req("gitcode", "POST", "https://gitcode.com/x", "tok")
    detail = ei.value.detail
    assert ei.value.status_code == 403
    assert detail["error_code"] == "repo_archived"
    assert detail["error_type"] == "RepoArchivedError"
    assert detail["failure_category"] == "repo_state_fault"
    assert detail["failure_layer"] == "git_repo_api"
    assert detail["request_id"] == "HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj"
    assert detail["recovery"]
    assert detail["failed_at"]


def test_project_not_found_404_normalized(monkeypatch):
    _install(monkeypatch,
             UpstreamAPIError("GET", "https://gitcode.com/x", 404,
                              "Project not found (request-id 772bb4c5e53b)"))
    with pytest.raises(HTTPException) as ei:
        api._vcs_req("gitcode", "GET", "https://gitcode.com/x", "tok")
    assert ei.value.status_code == 404
    assert ei.value.detail["error_code"] == "repo_archived"
    assert ei.value.detail["request_id"] == "772bb4c5e53b"


def test_plain_403_keeps_permission_code(monkeypatch):
    _install(monkeypatch,
             UpstreamAPIError("POST", "https://gitcode.com/x", 403,
                              '{"message":"Forbidden"}'))
    with pytest.raises(HTTPException) as ei:
        api._vcs_req("gitcode", "POST", "https://gitcode.com/x", "tok")
    detail = ei.value.detail
    assert detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"
    assert "repo_archived" not in str(detail)