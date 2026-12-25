import importlib

import pytest
from fastapi import HTTPException


gra = importlib.import_module("src.api.git_repo_api")
gitcode = importlib.import_module("src.domains.runtime.vcs.providers.gitcode")


def test_gitcode_rule_maps_milestone_id_to_upstream_milestone():
    rule = gitcode._RULES[("issues", "update")]
    assert rule["milestone_id"] == "milestone"
    native = gitcode.translate("issues", "update", {"milestone_id": 850012}, {})
    assert native == {"milestone": 850012}


def test_gitcode_translate_skips_empty_milestone():
    native = gitcode.translate("issues", "update", {"milestone_id": None}, {})
    assert native == {}


def _patch_transport(monkeypatch, get_resp, patch_resp, milestones=None):
    calls = []
    state = {"n": 0}

    def fake_req(provider, method, url, token, payload=None):
        calls.append((method, url, payload))
        if method == "GET":
            if "/milestones" in url:
                return milestones if milestones is not None else [_WEEKLY_03]
            if isinstance(get_resp, list):
                i = min(state["n"], len(get_resp) - 1)
                state["n"] += 1
                return get_resp[i]
            return get_resp
        return patch_resp

    monkeypatch.setattr(gra, "_vcs_req", fake_req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    return calls


_WEEKLY_03 = {"id": 3, "number": 850012, "title": "weekly-03",
              "url": "https://api.gitcode.com/api/v5/repos/grape-dev/grape/milestones/3"}


def test_update_issue_gitcode_backfills_repo_title_and_echoes_milestone(monkeypatch):
    calls = _patch_transport(
        monkeypatch,
        get_resp={"title": "issue title", "milestone": _WEEKLY_03},
        patch_resp={"number": 640, "state": "open"},
        milestones=[_WEEKLY_03],
    )
    resp = gra.update_issue(
        "grape-dev", "grape", 640,
        gra.IssueUpdateBody(milestone_id=850012),
        user={"auth_type": "session_token"}, p="gitcode",
    )
    patches = [c for c in calls if c[0] == "PATCH"]
    assert len(patches) == 1
    payload = patches[0][2]
    assert payload["milestone"] == 850012
    assert payload["repo"] == "grape"
    assert payload["title"] == "issue title"
    assert "milestone_id" not in payload
    assert resp["milestone"]["number"] == 850012
    assert resp["milestone"]["id"] == 3


def test_update_issue_gitcode_milestone_not_found_raises_400(monkeypatch):
    calls = _patch_transport(
        monkeypatch,
        get_resp={"title": "issue title", "milestone": {"number": 850012, "title": "weekly-03"}},
        patch_resp={"number": 640, "state": "open"},
        milestones=[_WEEKLY_03],
    )
    with pytest.raises(HTTPException) as ei:
        gra.update_issue(
            "grape-dev", "grape", 640,
            gra.IssueUpdateBody(milestone_id=999999),
            user={"auth_type": "session_token"}, p="gitcode",
        )
    assert ei.value.status_code == 400
    assert "milestone_id=999999" in ei.value.detail["message"]
    assert "不存在" in ei.value.detail["message"]
    assert [c for c in calls if c[0] == "PATCH"] == []


def test_update_issue_gitcode_stale_milestone_ignored_raises_422(monkeypatch):
    _patch_transport(
        monkeypatch,
        get_resp={"title": "issue title", "milestone": {"number": 111, "title": "old-weekly"}},
        patch_resp={"number": 640, "state": "open"},
        milestones=[_WEEKLY_03],
    )
    with pytest.raises(HTTPException) as ei:
        gra.update_issue(
            "grape-dev", "grape", 640,
            gra.IssueUpdateBody(milestone_id=850012),
            user={"auth_type": "session_token"}, p="gitcode",
        )
    assert ei.value.status_code == 422
    assert "milestone_id=850012" in ei.value.detail["message"]
    assert "上游忽略" in ei.value.detail["message"]
    assert "111" in ei.value.detail["message"]


def test_update_issue_gitcode_title_backfill_empty_raises_502(monkeypatch):
    calls = _patch_transport(
        monkeypatch,
        get_resp={"title": "", "milestone": None},
        patch_resp={"number": 640, "state": "open"},
    )
    with pytest.raises(HTTPException) as ei:
        gra.update_issue(
            "grape-dev", "grape", 640,
            gra.IssueUpdateBody(state="close"),
            user={"auth_type": "api_key", "username": "tester", "id": 1}, p="gitcode",
        )
    assert ei.value.status_code == 502
    assert "title" in ei.value.detail["message"]
    assert [c for c in calls if c[0] == "PATCH"] == []


def test_update_issue_gitcode_no_milestone_no_readback(monkeypatch):
    calls = _patch_transport(
        monkeypatch,
        get_resp={"title": "issue title"},
        patch_resp={"number": 640, "state": "opened"},
    )
    resp = gra.update_issue(
        "grape-dev", "grape", 640,
        gra.IssueUpdateBody(state="close"),
        user={"auth_type": "api_key", "username": "tester", "id": 1}, p="gitcode",
    )
    gets = [c for c in calls if c[0] == "GET"]
    patches = [c for c in calls if c[0] == "PATCH"]
    assert len(patches) == 1 and patches[0][2]["state"] == "close"
    assert len(gets) == 1
    assert resp == {"number": 640, "state": "opened"}


def test_update_issue_github_milestone_maps_and_verifies(monkeypatch):
    calls = _patch_transport(
        monkeypatch,
        get_resp={"milestone": {"number": 7, "title": "weekly"}},
        patch_resp={"number": 640},
    )
    resp = gra.update_issue(
        "o", "r", 640,
        gra.IssueUpdateBody(milestone_id=7),
        user={"auth_type": "session_token"}, p="github",
    )
    payload = [c for c in calls if c[0] == "PATCH"][0][2]
    assert payload == {"milestone": 7}
    assert "milestone_id" not in payload
    gets = [c for c in calls if c[0] == "GET"]
    assert len(gets) == 1
    assert resp["milestone"]["number"] == 7


def test_update_issue_gitcode_milestone_not_applied_raises_422(monkeypatch):
    calls = _patch_transport(
        monkeypatch,
        get_resp={"title": "issue title", "milestone": None},
        patch_resp={"number": 640, "state": "open"},
    )
    with pytest.raises(HTTPException) as ei:
        gra.update_issue(
            "grape-dev", "grape", 640,
            gra.IssueUpdateBody(milestone_id=850012),
            user={"auth_type": "session_token"}, p="gitcode",
        )
    assert ei.value.status_code == 422
    assert "milestone_id=850012" in ei.value.detail["message"]
    assert "上游忽略" in ei.value.detail["message"]
    assert "空" in ei.value.detail["message"]
    assert len([c for c in calls if c[0] == "PATCH"]) == 1


