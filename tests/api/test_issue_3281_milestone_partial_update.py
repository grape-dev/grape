import importlib

import pytest
from fastapi import HTTPException

gra = importlib.import_module("src.api.git_repo_api")

_USER = {"id": 1, "username": "milestone_3281_tester"}

_EXISTING = {"number": 850012, "id": 3, "title": "weekly-33",
             "description": "存量描述", "due_on": "2026-11-30",
             "state": "open"}


def _transport(monkeypatch, *, get_existing=None, patch_resp=None,
                post_resp=None, get_after_post=None, get_error=None,
                get_after_patch=None):
    calls = []

    _applied = {}
    _patched = False

    def fake_req(provider, method, url, token, payload=None):
        nonlocal _patched
        calls.append({"method": method, "url": url, "payload": payload})
        if method == "PATCH":
            _patched = True
            _applied.update(payload or {})
            return patch_resp if patch_resp is not None else dict(_EXISTING, **_applied)
        if method == "GET" and get_error is not None and "/milestones" in url:
            raise get_error
        if (method == "GET" and get_after_patch is not None and _patched
                and "/milestones" in url):
            return get_after_patch
        if method == "GET" and get_after_post is not None:
            return get_after_post
        if method == "GET" and "/milestones/" in url:
            _base = dict(_EXISTING) if get_existing is None else dict(get_existing)
            _base.update(_applied)
            return _base
        if method == "POST":
            return post_resp
        if method == "GET":
            return get_after_post
        raise AssertionError(f"unexpected call: {method} {url}")

    monkeypatch.setattr(gra, "_vcs_req", fake_req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    return calls


def _patches(calls):
    return [c for c in calls if c["method"] == "PATCH"]


def _gets(calls):
    return [c for c in calls if c["method"] == "GET"]


def test_update_due_on_only_backfills_title_and_keeps_others(monkeypatch):
    calls = _transport(monkeypatch, patch_resp={**_EXISTING, "due_on": "2026-12-20"})
    resp = gra.update_milestone("grape-dev", "grape", 850012,
                               gra.MilestoneUpdateBody(due_on="2026-12-20"),
                               user=_USER, p="gitcode")
    assert len(_gets(calls)) == 1, "缺字段时必须先 GET 存量"
    patch = _patches(calls)[0]
    assert patch["payload"]["due_on"] == "2026-12-20"
    assert patch["payload"]["title"] == "weekly-33", "未传 title 用存量补齐"
    assert "description" not in patch["payload"], "未传字段不得清空"
    assert patch["payload"]["state"] == "open", "未传 state 必须回填当前状态"
    assert resp["due_on"] == "2026-12-20"
    assert resp["title"] == "weekly-33"


def test_update_state_only_backfills_title_and_due_on(monkeypatch):
    calls = _transport(monkeypatch)
    resp = gra.update_milestone("grape-dev", "grape", 850012,
                               gra.MilestoneUpdateBody(state="closed"),
                               user=_USER, p="gitcode")
    patch = _patches(calls)[0]
    assert patch["payload"]["state"] == "closed"
    assert patch["payload"]["title"] == "weekly-33"
    assert patch["payload"]["due_on"] == "2026-11-30", "未传 due_on 用存量补齐（不清空）"
    assert resp["due_on"] == "2026-11-30", "due_on 保留原值"


def test_update_explicit_empty_string_not_passed_through(monkeypatch):
    calls = _transport(monkeypatch, patch_resp={**_EXISTING, "due_on": "2026-12-20"},
                       get_existing={**_EXISTING, "due_on": "2026-12-20"})
    gra.update_milestone("grape-dev", "grape", 850012,
                         gra.MilestoneUpdateBody(title="", due_on="2026-12-20"),
                         user=_USER, p="gitcode")
    patch = _patches(calls)[0]
    assert patch["payload"]["title"] == "weekly-33"
    assert patch["payload"]["due_on"] == "2026-12-20"


def test_update_empty_body_keeps_passthrough(monkeypatch):
    calls = _transport(monkeypatch)
    gra.update_milestone("grape-dev", "grape", 850012,
                         gra.MilestoneUpdateBody(),
                         user=_USER, p="gitcode")
    assert _gets(calls) == []
    assert _patches(calls)[0]["payload"] == {}


def test_update_nonexistent_number_still_404(monkeypatch):
    def fake_req(provider, method, url, token, payload=None):
        if method == "GET":
            raise HTTPException(status_code=404,
                                detail={"code": 404, "message": "not found"})
        raise HTTPException(status_code=404,
                            detail={"code": 404, "message": "milestone not found"})

    monkeypatch.setattr(gra, "_vcs_req", fake_req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    with pytest.raises(HTTPException) as ei:
        gra.update_milestone("grape-dev", "grape", 999999,
                             gra.MilestoneUpdateBody(due_on="2026-12-20"),
                             user=_USER, p="gitcode")
    assert ei.value.status_code == 404


def test_update_github_no_get_no_backfill(monkeypatch):
    calls = _transport(monkeypatch)
    gra.update_milestone("grape-dev", "grape", 850012,
                         gra.MilestoneUpdateBody(due_on="2026-12-11"),
                         user=_USER, p="github")
    assert _gets(calls) == []
    assert _patches(calls)[0]["payload"] == {"due_on": "2026-12-11T00:00:00Z"}


def test_create_reads_back_real_due_on(monkeypatch):
    calls = _transport(
        monkeypatch,
        post_resp={"number": 850013, "id": 4, "title": "weekly-34",
                   "state": "active", "due_on": None},
        get_after_post={"number": 850013, "id": 4, "title": "weekly-34",
                        "state": "open", "due_on": "2026-12-31"},
    )
    resp = gra.create_milestone("grape-dev", "grape",
                                gra.MilestoneCreateBody(title="weekly-34",
                                                        due_on="2026-12-31"),
                                user=_USER, p="gitcode")
    assert resp["due_on"] == "2026-12-31", "create 响应 due_on 与回读一致（非 null）"
    gets = _gets(calls)
    assert len(gets) == 1 and "/milestones/850013" in gets[0]["url"]
    assert resp["state"] == "open"


def test_create_readback_failure_degrades_to_original(monkeypatch):
    from src.domains.mgmt.user.repo_manager import UpstreamAPIError

    def fake_req(provider, method, url, token, payload=None):
        if method == "POST":
            return {"number": 850013, "title": "weekly-34", "state": "active",
                    "due_on": None}
        raise UpstreamAPIError("GET", url, 503, "service unavailable")

    monkeypatch.setattr(gra, "_vcs_req", fake_req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    resp = gra.create_milestone("grape-dev", "grape",
                                gra.MilestoneCreateBody(title="weekly-34",
                                                        due_on="2026-12-31"),
                                user=_USER, p="gitcode")
    assert resp["number"] == 850013
    assert "due_on" in resp and resp["due_on"] is None, "降级返回原响应"


def test_create_github_no_readback(monkeypatch):
    calls = _transport(
        monkeypatch,
        post_resp={"number": 7, "title": "v1", "state": "open", "due_on": None},
    )
    gra.create_milestone("grape-dev", "grape",
                         gra.MilestoneCreateBody(title="v1"),
                         user=_USER, p="github")
    assert [c["method"] for c in calls] == ["POST"], "github 不得新增回读 GET"


def test_update_preserves_closed_state_when_omitting_state(monkeypatch):
    closed = {**_EXISTING, "state": "closed"}
    calls = _transport(monkeypatch, get_existing=closed)
    resp = gra.update_milestone("grape-dev", "grape", 850012,
                                gra.MilestoneUpdateBody(title="renamed"),
                                user=_USER, p="gitcode")
    patch = _patches(calls)[0]
    assert patch["payload"]["state"] == "closed"
    assert patch["payload"]["title"] == "renamed"
    assert resp["state"] == "closed"


@pytest.mark.parametrize("raw_state", ["active", "opened", "open"])
def test_update_preserves_open_state_when_omitting_state(raw_state, monkeypatch):
    opened = {**_EXISTING, "state": raw_state}
    calls = _transport(monkeypatch, get_existing=opened)
    resp = gra.update_milestone("grape-dev", "grape", 850012,
                                gra.MilestoneUpdateBody(description="new"),
                                user=_USER, p="gitcode")
    patch = _patches(calls)[0]
    assert patch["payload"]["state"] == "open"
    assert patch["payload"]["title"] == "weekly-33"
    assert patch["payload"]["due_on"] == "2026-11-30"
    assert resp["state"] == "open"


@pytest.mark.parametrize("bad_state", [None, ""])
def test_update_readback_missing_state_fails_closed(bad_state, monkeypatch):
    broken = {k: v for k, v in _EXISTING.items() if k != "state"}
    if bad_state is not None:
        broken["state"] = bad_state
    calls = _transport(monkeypatch, get_existing=broken)
    with pytest.raises(HTTPException) as ei:
        gra.update_milestone("grape-dev", "grape", 850012,
                             gra.MilestoneUpdateBody(title="renamed"),
                             user=_USER, p="gitcode")
    assert ei.value.status_code == 400
    assert "state" in str(ei.value.detail)
    assert _patches(calls) == []


def test_update_readback_unavailable_fails_closed(monkeypatch):
    calls = _transport(monkeypatch, get_error=RuntimeError("upstream down"))
    with pytest.raises(HTTPException) as ei:
        gra.update_milestone("grape-dev", "grape", 850012,
                             gra.MilestoneUpdateBody(title="renamed"),
                             user=_USER, p="gitcode")
    assert ei.value.status_code == 502
    assert _patches(calls) == []


def test_update_state_reset_by_upstream_returns_422(monkeypatch):
    closed = {**_EXISTING, "state": "closed"}
    calls = _transport(monkeypatch, get_existing=closed,
                       patch_resp={**closed, "state": "open"},
                       get_after_patch={**closed, "state": "open"})
    with pytest.raises(HTTPException) as ei:
        gra.update_milestone("grape-dev", "grape", 850012,
                             gra.MilestoneUpdateBody(title="renamed"),
                             user=_USER, p="gitcode")
    assert ei.value.status_code == 422
    assert "state" in str(ei.value.detail)
    assert len(_patches(calls)) == 1
    assert len(_gets(calls)) == 2, "写后回读应只补一次 GET"


def test_update_state_and_due_on_verification_shares_readback(monkeypatch):
    closed = {**_EXISTING, "state": "closed"}
    calls = _transport(monkeypatch, get_existing=closed,
                       patch_resp={**closed, "state": "open", "due_on": None},
                       get_after_patch={**closed, "state": "open", "due_on": None})
    with pytest.raises(HTTPException) as ei:
        gra.update_milestone("grape-dev", "grape", 850012,
                             gra.MilestoneUpdateBody(title="renamed",
                                                     due_on="2026-12-20"),
                             user=_USER, p="gitcode")
    assert ei.value.status_code == 422
    assert len(_gets(calls)) == 2, "state 与 due_on 写后校验必须复用同一次读回"
