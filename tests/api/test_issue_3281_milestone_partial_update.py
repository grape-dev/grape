"""Issue #3281：milestones update 部分字段更新（读改写补齐）+ create 回读 due_on。

Seam（公开接口，与 tests/api/test_milestone_due_on_contract.py 同缝）：
src.api.git_repo_api.update_milestone / create_milestone（provider 透传缝 _vcs_req）。

- AC1 gitcode update 只传 due_on → 先 GET 存量补齐 title，PATCH 全量必填字段，
  未传字段（description/state）不清空（不进 payload）。
- AC2 gitcode update 只传 state → PATCH 补齐存量 title + due_on。
- 显式空串不透传：due_on="" / title="" 不进 PATCH payload（存量约定不变）。
- AC4 number 不存在 → 仍 404（语义不变）；github 无 GET 前置、payload 原样（零回归）。
- AC3 gitcode create 响应 due_on 为空 → 回读 GET 补真实 due_on（与 list 口径一致）；
  回读失败 → 降级返回原响应（不抛错）。
"""
import importlib

import pytest
from fastapi import HTTPException

gra = importlib.import_module("src.api.git_repo_api")

_USER = {"id": 1, "username": "milestone_3281_tester"}

_EXISTING = {"number": 850012, "id": 3, "title": "weekly-33",
             "description": "存量描述", "due_on": "2026-11-30",
             "state": "open"}


def _transport(monkeypatch, *, get_existing=None, patch_resp=None,
                post_resp=None, get_after_post=None, get_error=None):
    calls = []

    _applied = {}  # 模拟真实上游：PATCH 落库后，后续 GET 回显已写入值

    def fake_req(provider, method, url, token, payload=None):
        calls.append({"method": method, "url": url, "payload": payload})
        if method == "GET" and get_error is not None and "/milestones/" in url:
            raise get_error
        if method == "GET" and get_after_post is not None:
            return get_after_post
        if method == "PATCH":
            _applied.update(payload or {})
            return patch_resp if patch_resp is not None else dict(_EXISTING, **_applied)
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


# ---------- AC1：due_on-only ----------
def test_update_due_on_only_backfills_title_and_keeps_others(monkeypatch):
    """AC1：gitcode 只传 due_on → GET 存量补 title，PATCH 含全量必填字段；
    description/state 不在 payload（不清空）。"""
    calls = _transport(monkeypatch, patch_resp={**_EXISTING, "due_on": "2026-12-20"})
    resp = gra.update_milestone("grape-dev", "grape", 850012,
                               gra.MilestoneUpdateBody(due_on="2026-12-20"),
                               user=_USER, p="gitcode")
    assert len(_gets(calls)) == 1, "缺字段时必须先 GET 存量"
    patch = _patches(calls)[0]
    assert patch["payload"]["due_on"] == "2026-12-20"
    assert patch["payload"]["title"] == "weekly-33", "未传 title 用存量补齐"
    assert "description" not in patch["payload"], "未传字段不得清空"
    assert "state" not in patch["payload"]
    assert resp["due_on"] == "2026-12-20"
    assert resp["title"] == "weekly-33"


# ---------- AC2：state-only ----------
def test_update_state_only_backfills_title_and_due_on(monkeypatch):
    """AC2：gitcode 只传 state → PATCH 补齐存量 title + due_on（保留原 due_on）。"""
    calls = _transport(monkeypatch)
    resp = gra.update_milestone("grape-dev", "grape", 850012,
                               gra.MilestoneUpdateBody(state="closed"),
                               user=_USER, p="gitcode")
    patch = _patches(calls)[0]
    assert patch["payload"]["state"] == "closed"
    assert patch["payload"]["title"] == "weekly-33"
    assert patch["payload"]["due_on"] == "2026-11-30", "未传 due_on 用存量补齐（不清空）"
    assert resp["due_on"] == "2026-11-30", "due_on 保留原值"


# ---------- 显式空串 / 空 body ----------
def test_update_explicit_empty_string_not_passed_through(monkeypatch):
    """显式空串不透传：title="" 以存量补齐（空串本身不进 payload）。"""
    calls = _transport(monkeypatch, patch_resp={**_EXISTING, "due_on": "2026-12-20"},
                       get_existing={**_EXISTING, "due_on": "2026-12-20"})
    gra.update_milestone("grape-dev", "grape", 850012,
                         gra.MilestoneUpdateBody(title="", due_on="2026-12-20"),
                         user=_USER, p="gitcode")
    patch = _patches(calls)[0]
    assert patch["payload"]["title"] == "weekly-33"
    assert patch["payload"]["due_on"] == "2026-12-20"


def test_update_empty_body_keeps_passthrough(monkeypatch):
    """全空 body：无字段可改 → 不做 GET 前置，空对象透传（存量行为不变）。"""
    calls = _transport(monkeypatch)
    gra.update_milestone("grape-dev", "grape", 850012,
                         gra.MilestoneUpdateBody(),
                         user=_USER, p="gitcode")
    assert _gets(calls) == []
    assert _patches(calls)[0]["payload"] == {}


# ---------- AC4：404 语义 / github 零回归 ----------
def test_update_nonexistent_number_still_404(monkeypatch):
    """AC4：number 不存在 → GET 404 后走存量直 PATCH，上游 404 原样透传。"""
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
    """AC4：github 无全量 PATCH 约束 → 不做 GET 前置，payload 原样（零回归）。"""
    calls = _transport(monkeypatch)
    gra.update_milestone("grape-dev", "grape", 850012,
                         gra.MilestoneUpdateBody(due_on="2026-12-11"),
                         user=_USER, p="github")
    assert _gets(calls) == []
    assert _patches(calls)[0]["payload"] == {"due_on": "2026-12-11T00:00:00Z"}


# ---------- AC3：create 回读 due_on ----------
def test_create_reads_back_real_due_on(monkeypatch):
    """AC3：gitcode create 响应 due_on 为空 → 回读 GET 补真实 due_on（非 null）。"""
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
    """回读失败（上游故障）→ 降级返回原响应并记日志（不抛错、不清空响应）。"""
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
    """AC4：github create 保持原语义（响应 due_on 为空也不额外回读）。"""
    calls = _transport(
        monkeypatch,
        post_resp={"number": 7, "title": "v1", "state": "open", "due_on": None},
    )
    gra.create_milestone("grape-dev", "grape",
                         gra.MilestoneCreateBody(title="v1"),
                         user=_USER, p="github")
    assert [c["method"] for c in calls] == ["POST"], "github 不得新增回读 GET"
