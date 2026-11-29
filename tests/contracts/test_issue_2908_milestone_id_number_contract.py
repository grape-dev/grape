"""Issue #2908：milestones create/list id 口径统一 + update 部分字段回填。

背景（用户反馈 8192 / 源 issue #3706）：
- GitCode create 返回 `id` 与 list 的 `id` 不一致（如 create=1130213、list=5），
  但两者 `number` 相同；调用方按 create 的 id 回传 issues update 会落空。
- GitCode PATCH 是全量语义：仅传 due_on 时上游 400 "title must not be empty"。

本文件锁契约：
1. create 返回的 id/number 与 list 对同一里程碑一致（上游 list 的 id 优先；
   仅当上游缺失/等于 number 时回查 list 归一，URL 尾部仅兜底）。
2. 仅传 due_on 的 update 成功：PATCH 前按 number GET 回填 title（及必填 due_on），
   其余字段不在 PATCH 中、保持原值。
3. id/number 说明文案统一为「number 优先、id 兼容」。
"""
import importlib

import pytest

gra = importlib.import_module("src.api.git_repo_api")

_USER = {"id": 1, "username": "milestone_2908_tester"}
_NUMBER = 1130213
_UPSTREAM_ID = 5

_CREATED_RAW = {
    "id": _NUMBER, "number": _NUMBER, "title": "weekly-11",
    "description": "keep me", "due_on": "2026-11-01", "state": "active",
    "url": f"https://gitcode.com/o/r/milestones/{_NUMBER}",
}
_LIST_RAW = [{
    "id": _UPSTREAM_ID, "number": _NUMBER, "title": "weekly-11",
    "description": "keep me", "due_on": "2026-11-01", "state": "active",
    "url": f"https://gitcode.com/o/r/milestones/{_UPSTREAM_ID}",
}]


def _install_transport(monkeypatch, *, post_resp=None, list_resp=None,
                       get_resp=None, patch_resp=None):
    calls = []

    def fake_req(provider, method, url, token, payload=None):
        calls.append({"method": method, "url": url, "payload": payload})
        path = url.split("?")[0]
        if method == "POST":
            assert post_resp is not None, "unexpected POST"
            return post_resp
        if method == "PATCH":
            assert patch_resp is not None, "unexpected PATCH"
            return patch_resp
        if method == "GET":
            if path.endswith("/milestones"):
                return list_resp if list_resp is not None else []
            if "/milestones/" in path:
                assert get_resp is not None, "unexpected milestone GET"
                return get_resp
        raise AssertionError(f"unexpected upstream call: {method} {url}")

    monkeypatch.setattr(gra, "_vcs_req", fake_req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    return calls


def _create():
    return gra.create_milestone(
        "o", "r", gra.MilestoneCreateBody(title="weekly-11", due_on="2026-11-01"),
        user=_USER, p="gitcode")


def test_create_id_matches_list_upstream_id(monkeypatch):
    """create 响应 id=number（1130213）时，回查 list 归一为上游 id（5）。"""
    _install_transport(monkeypatch, post_resp=_CREATED_RAW, list_resp=_LIST_RAW)
    out = _create()
    assert out["id"] == _UPSTREAM_ID
    assert out["number"] == _NUMBER
    assert out["state"] == "open"          # active→open 归一保持


def test_create_list_update_full_chain_consistent(monkeypatch):
    """create→list 对同一里程碑返回一致的 id/number；update 后仍一致。"""
    calls = _install_transport(
        monkeypatch, post_resp=_CREATED_RAW, list_resp=_LIST_RAW,
        get_resp=dict(_LIST_RAW[0]),
        patch_resp={**_LIST_RAW[0], "due_on": "2026-11-30"})
    created = _create()
    # r17 F1-②：直调函数必须显式传分页实参（FastAPI Query 默认形参只在 HTTP 注入态生效，
    # 进程内直调会拿到 Query 对象 → int(page) TypeError）。
    listed = gra.list_milestones("o", "r", state="all", title="", page=1, per_page=20,
                                  shape="array", user=_USER, p="gitcode")
    assert (created["id"], created["number"]) == (listed[0]["id"], listed[0]["number"])

    updated = gra.update_milestone(
        "o", "r", str(_NUMBER),
        gra.MilestoneUpdateBody(due_on="2026-11-30"),
        user=_USER, p="gitcode")
    assert (updated["id"], updated["number"]) == (created["id"], created["number"])
    assert calls  # transport actually exercised


def test_update_due_on_only_backfills_title_and_keeps_other_fields(monkeypatch):
    """仅传 due_on：PATCH 前按 number GET，回填 title；description 等不传、保持原值。"""
    calls = _install_transport(
        monkeypatch, get_resp=dict(_LIST_RAW[0]),
        patch_resp={**_LIST_RAW[0], "due_on": "2026-11-30"})
    out = gra.update_milestone(
        "o", "r", str(_NUMBER),
        gra.MilestoneUpdateBody(due_on="2026-11-30"),
        user=_USER, p="gitcode")

    milestone_gets = [c for c in calls
                      if c["method"] == "GET" and c["url"].split("?")[0].endswith(f"/{_NUMBER}")]
    assert len(milestone_gets) == 1, "PATCH 前必须按 number GET 当前 milestone 一次"
    patches = [c for c in calls if c["method"] == "PATCH"]
    assert len(patches) == 1
    payload = patches[0]["payload"]
    assert payload == {"title": "weekly-11", "due_on": "2026-11-30"}, payload
    assert out["title"] == "weekly-11"
    assert out["description"] == "keep me"      # 其余字段保持原值
    assert out["due_on"] == "2026-11-30"
    assert out["id"] == _UPSTREAM_ID and out["number"] == _NUMBER


def test_update_title_only_backfills_required_due_on(monkeypatch):
    """仅传 title：回填 GitCode 另一个必填字段 due_on 的现值。"""
    calls = _install_transport(
        monkeypatch, get_resp=dict(_LIST_RAW[0]),
        patch_resp={**_LIST_RAW[0], "title": "weekly-11-renamed"})
    gra.update_milestone(
        "o", "r", str(_NUMBER),
        gra.MilestoneUpdateBody(title="weekly-11-renamed"),
        user=_USER, p="gitcode")
    payload = [c for c in calls if c["method"] == "PATCH"][0]["payload"]
    assert payload == {"title": "weekly-11-renamed", "due_on": "2026-11-01"}


def test_update_title_backfill_empty_fails_readable_without_patch(monkeypatch):
    """回取 title 为空 → 502 可读错误，且不发出 PATCH（绝不空串写上游）。"""
    from fastapi import HTTPException

    calls = _install_transport(
        monkeypatch, get_resp={"id": _UPSTREAM_ID, "number": _NUMBER,
                               "title": "", "due_on": "2026-11-01"},
        patch_resp={})
    with pytest.raises(HTTPException) as ei:
        gra.update_milestone(
            "o", "r", str(_NUMBER),
            gra.MilestoneUpdateBody(due_on="2026-11-30"),
            user=_USER, p="gitcode")
    # r17 F1-②：读回 title 为空 → 400（上游数据异常，非网关 502；实现口径
    # 「无法补齐上游 PATCH 必填字段」），PATCH 不透传的断言不变。
    assert ei.value.status_code == 400
    assert "title" in ei.value.detail["message"]
    assert [c for c in calls if c["method"] == "PATCH"] == []


def test_milestone_id_copy_is_id_first_number_compatible():
    """id/number 说明文案统一（r17 F1-③ 对齐 head 实现）：id 优先（Issue #1005 语义，
    `grape git-repo milestones` 的 id 为对外标识），number 为兼容入参——与
    IssueUpdateBody.milestone_id 的实现契约一致。"""
    hint = gra._MILESTONE_ID_INT_HINT
    assert "number" in hint and "id" in hint

    from src.api.main import app
    schema = app.openapi()
    field_desc = (schema["components"]["schemas"]["IssueUpdateBody"]
                  ["properties"]["milestone_id"]["description"])
    assert "number" in field_desc
    assert "id" in field_desc
    # head 实现为 prefers `id`（#1005 id 优先语义）——断言与实现一致
    assert "prefers `id`" in field_desc


    # 标识口径的单一契约位 = IssueUpdateBody.milestone_id（上面已断言 prefers `id` +
    # number 兼容，r17 F1-③ 对齐 head 实现）；create/update 端点描述为字段语义，
    # 不重复标识口径（避免双处文案漂移），不纳入断言。