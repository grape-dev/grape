"""Issue #7088: priority/issue_type must land on create and be rejected when unsupported.

Covers both create paths without upstream calls:
- git-repo proxy: native payload mapping + write-after-read verification;
- unified create: route parsing/validation and field pass-through;
- detail readback: VCS issue fields surface as top-level priority/issue_type.
"""
import asyncio
import importlib
import json
import urllib.request

import pytest
from fastapi import HTTPException

gra = importlib.import_module("src.api.git_repo_api")
fields = importlib.import_module("src.domains.runtime.vcs.issue_create_fields")
issues_mod = importlib.import_module("src.domains.runtime.routes.issues")
issues_center = importlib.import_module("src.domains.runtime.issues_center")
org_context = importlib.import_module("src.api.org_context")

_USER = {"auth_type": "session_token", "id": "7", "username": "alice"}


class _FakeResp:
    def __init__(self, data):
        self._data = json.dumps(data).encode()
        self.headers = {}

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _patch_transport(monkeypatch, readback):
    calls = []

    def fake_req(provider, method, url, token, payload=None):
        calls.append({"provider": provider, "method": method,
                      "url": url, "payload": payload})
        if method == "GET":
            return readback
        return {"number": 640, "id": 640, "title": "t", "state": "opened"}

    monkeypatch.setattr(gra, "_vcs_req", fake_req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    return calls


# ---------- shared validation / mapping ----------

def test_gitcode_native_fields_map_priority_to_severity():
    assert fields.issue_create_native_fields(
        "gitcode", 3, "Task-任务") == {
            "issue_severity": "3", "issue_type": "Task-任务"}


@pytest.mark.parametrize("bad", [0, -1, "abc", "  "])
def test_priority_rejects_non_positive_or_non_numeric(bad):
    with pytest.raises(fields.IssueFieldError) as exc:
        fields.normalize_priority(bad)
    assert exc.value.field == "priority"
    assert exc.value.code == "invalid_issue_field"


@pytest.mark.parametrize("bad", [123, "   "])
def test_issue_type_rejects_non_string_or_blank(bad):
    with pytest.raises(fields.IssueFieldError) as exc:
        fields.normalize_issue_type(bad)
    assert exc.value.field == "issue_type"


def test_unsupported_provider_rejects_explicit_field():
    with pytest.raises(fields.IssueFieldError) as exc:
        fields.issue_create_native_fields("github", 3, "")
    assert exc.value.code == "unsupported_issue_field"


def test_verify_reports_silent_default():
    problems = fields.verify_issue_create_fields(
        {"priority": 1, "issue_type": "Feature-功能需求"}, 3, "Task-任务")
    assert problems["priority"] == {"requested": 3, "actual": 1}
    assert problems["issue_type"] == {"requested": "Task-任务",
                                      "actual": "Feature-功能需求"}
    assert fields.verify_issue_create_fields(
        {"priority": 3, "issue_type": "Task-任务"}, 3, "Task-任务") is None


# ---------- git-repo proxy create ----------

def test_gitrepo_create_forwards_fields_and_verifies(monkeypatch):
    calls = _patch_transport(monkeypatch, {"number": 640, "priority": 3,
                                           "issue_type": "Task-任务"})
    gra.create_issue(
        "grape-dev", "grape",
        gra.IssueCreateBody(title="t", body="b", priority=3, issue_type="Task-任务"),
        user=_USER, p="gitcode")
    posts = [c for c in calls if c["method"] == "POST"]
    assert len(posts) == 1
    assert posts[0]["payload"]["issue_severity"] == "3"
    assert posts[0]["payload"]["issue_type"] == "Task-任务"
    assert "priority" not in posts[0]["payload"]
    assert any(c["method"] == "GET" and c["url"].endswith("/issues/640")
               for c in calls)


def test_gitrepo_create_returns_422_when_field_not_applied(monkeypatch):
    _patch_transport(monkeypatch, {"number": 640, "priority": 1,
                                   "issue_type": "Feature-功能需求"})
    with pytest.raises(HTTPException) as exc:
        gra.create_issue(
            "grape-dev", "grape",
            gra.IssueCreateBody(title="t", body="b", priority=3, issue_type="Task-任务"),
            user=_USER, p="gitcode")
    assert exc.value.status_code == 422
    assert exc.value.detail["error_code"] == "issue_field_not_applied"
    assert exc.value.detail["created"] is True
    assert exc.value.detail["issue_number"] == 640


def test_gitrepo_create_rejects_invalid_priority_before_write(monkeypatch):
    calls = _patch_transport(monkeypatch, {"number": 640})
    with pytest.raises(HTTPException) as exc:
        gra.create_issue(
            "grape-dev", "grape",
            gra.IssueCreateBody(title="t", body="b", priority=0),
            user=_USER, p="gitcode")
    assert exc.value.status_code == 422
    assert exc.value.detail["field"] == "priority"
    assert not [c for c in calls if c["method"] == "POST"]


def test_gitrepo_create_rejects_unsupported_provider(monkeypatch):
    calls = _patch_transport(monkeypatch, {"number": 640})
    with pytest.raises(HTTPException) as exc:
        gra.create_issue(
            "grape-dev", "grape",
            gra.IssueCreateBody(title="t", body="b", issue_type="Task-任务"),
            user=_USER, p="github")
    assert exc.value.status_code == 422
    assert exc.value.detail["error_code"] == "unsupported_issue_field"
    assert not [c for c in calls if c["method"] == "POST"]


def test_vcs_api_client_gitcode_payload_uses_native_fields(monkeypatch):
    captured = []

    class _Req:
        def __init__(self, url, data=None, method="", headers=None):
            self.url, self.data, self.method, self.headers = url, data, method, headers or {}

    monkeypatch.setattr(urllib.request, "Request", _Req)
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=30: (
        captured.append(req), _FakeResp({"number": 640, "id": 640}))[1])
    from src.domains.runtime.vcs.api_client import VcsApiClient

    VcsApiClient("gitcode", "TK", "o", "r").create_issue(
        "T", "b", priority=3, issue_type="Task-任务")
    body = captured[-1].data.decode()
    assert "issue_severity=3" in body
    assert "issue_type=Task-%E4%BB%BB%E5%8A%A1" in body or "issue_type=Task-任务" in body


# ---------- unified create route ----------

def test_unified_create_passes_fields(monkeypatch):
    captured = {}

    async def _fake_create(body, user):
        captured["body"] = body
        return {"ok": True, "issue_number": 1, "created": True}

    monkeypatch.setattr(issues_center, "create_task_via_issue", _fake_create)
    monkeypatch.setattr(issues_mod, "check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(org_context, "validate_org_scene_entry", lambda *a, **k: None)
    out = asyncio.run(issues_mod.create_issue(
        "test", "i7088",
        {"repo_key": "gitcode:test/i7088", "title": "t", "description": "d",
         "priority": 3, "issue_type": "Task-任务"},
        {"id": 1, "auth_type": "jwt", "org_id": ""}))
    assert out["ok"] is True
    assert captured["body"].priority == 3
    assert captured["body"].issue_type == "Task-任务"


def test_unified_create_rejects_invalid_field(monkeypatch):
    called = {"n": 0}

    async def _fake_create(body, user):
        called["n"] += 1
        return {}

    monkeypatch.setattr(issues_center, "create_task_via_issue", _fake_create)
    monkeypatch.setattr(issues_mod, "check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(org_context, "validate_org_scene_entry", lambda *a, **k: None)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(issues_mod.create_issue(
            "test", "i7088",
            {"repo_key": "gitcode:test/i7088", "title": "t", "description": "d",
             "priority": -1},
            {"id": 1, "auth_type": "jwt", "org_id": ""}))
    assert exc.value.status_code == 422
    assert exc.value.detail["field"] == "priority"
    assert called["n"] == 0


# ---------- detail readback ----------

def test_detail_vcs_readback_exposes_priority_and_type(monkeypatch):
    monkeypatch.setattr(issues_mod, "_vcs_issue_lookup", lambda *a, **k: {
        "provider": "gitcode",
        "issue": {"state": "opened", "labels": [], "priority": 3,
                  "issue_type": "Task-任务"},
    })
    out = issues_mod._issue_vcs_readback("o", "r", "1", {})
    assert out["priority"] == 3
    assert out["issue_type"] == "Task-任务"
    assert out["state"] == "opened"