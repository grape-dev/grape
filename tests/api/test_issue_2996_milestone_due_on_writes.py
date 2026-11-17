"""Issue #2996：milestones create/update 的 due_on 写入闭环。

锁四条用户可见行为（公开接口 seam = create_milestone / update_milestone）：
1. 非法 due_on 格式本地 400（可读文案），零上游外呼；合法 `YYYY-MM-DD` / ISO8601 归一；
2. update 只传部分字段时，自动读回并回填 title（及上游必填的 due_on），消除 400
   "title must not be empty"；
3. create/update 写入后读回里程碑校验 due_on 已落库；上游静默忽略（回读为 null/不一致）
   → 422 显式报错，不再假成功；回读成功则响应回显落库后的 due_on；
4. 契约描述与行为同步（create 必填 due_on、update 可只传变动字段）；
5. 回读异常的出口语义与文档口径（QA 复审）：GET 回读异常 → 502（写可能已成功，
   与 #640/#1005 写后守卫一致）；回读未命中 → 保留写入响应 + warning 留痕；
   文档/契约的回填范围限 GitCode、读回范围限 GitCode/GitHub（Gitee 未实证不声明）。
"""
import importlib
import re
from pathlib import Path

import pytest
from fastapi import HTTPException

gra = importlib.import_module("src.api.git_repo_api")
gitcode = importlib.import_module("src.domains.runtime.vcs.providers.gitcode")

_USER = {"id": 1, "username": "milestone_due_on_write_tester"}

_ROOT = Path(__file__).resolve().parents[2]
_DOC_OPENAPI = _ROOT / "docs" / "openapi" / "10-git-repos.md"
_DOC_HELP = _ROOT / "help" / "api" / "10-git-repos.md"


def _transport(monkeypatch, items=None, create_resp=None, ignore_due_on=False,
               get_items=None, get_error=None):
    """假上游：GET /milestones 返回当前列表，POST/PATCH 写入内存表并回显。

    ignore_due_on=True 模拟上游 200 但静默忽略 due_on（读回仍为 None）。
    get_items 指定 GET 返回的列表（覆盖内存表，模拟未命中/分页截断）；
    get_error 给定时 GET 抛该异常（模拟回读上游不可用）。
    """
    calls = []
    store = {str(m.get("number")): dict(m) for m in (items or [])}

    def fake_req(provider, method, url, token, payload=None):
        calls.append({"provider": provider, "method": method,
                      "url": url, "payload": payload})
        if method == "GET" and url.split("?")[0].endswith("/milestones"):
            if get_error is not None:
                raise get_error
            return list(get_items if get_items is not None else store.values())
        if method == "POST":
            resp = dict(create_resp or {"number": 9001, "title": "probe",
                                        "state": "active"})
            stored = dict(resp)
            if payload and payload.get("due_on") and not ignore_due_on:
                stored["due_on"] = payload["due_on"]
            if "number" in resp:
                store[str(resp["number"])] = stored
            return resp
        if method == "PATCH":
            num = url.rstrip("/").split("/")[-1]
            cur = dict(store.get(num, {"number": num}))
            cur.update(payload or {})
            if ignore_due_on and payload and "due_on" in payload:
                cur["due_on"] = None
            store[num] = cur
            return dict(cur)
        return {}

    monkeypatch.setattr(gra, "_vcs_req", fake_req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    return calls


def _patches(calls):
    return [c for c in calls if c["method"] == "PATCH"]


# ---------- 1. due_on 格式校验 / 归一 ----------

@pytest.mark.parametrize("bad", ["2026/11/30", "20261130", "2026-13-01", "2026-02-30",
                                 "not-a-date", "2026-11-30T99:99:99Z"])
def test_invalid_due_on_rejected_locally_readable(bad, monkeypatch):
    """非法 due_on → 本地 400 可读文案，零上游外呼。"""
    calls = _transport(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        gra.create_milestone("example-user", "example-repo",
                             gra.MilestoneCreateBody(title="probe", due_on=bad),
                             user=_USER, p="gitcode")
    assert ei.value.status_code == 400
    msg = str(ei.value.detail)
    assert "due_on" in msg and ("格式" in msg or "YYYY-MM-DD" in msg), \
        f"400 文案必须点明 due_on 与合法格式: {msg}"
    assert not calls, "格式校验必须发生在上游调用之前（零外呼）"


def test_valid_due_on_formats_normalized(monkeypatch):
    """YYYY-MM-DD 与 ISO8601 datetime 均接受；gitcode 归一为日期形态。"""
    calls = _transport(monkeypatch, create_resp={"number": 9001, "title": "probe",
                                                 "state": "active",
                                                 "due_on": "2026-11-30"})
    gra.create_milestone("example-user", "example-repo",
                         gra.MilestoneCreateBody(title="probe", due_on="2026-11-30"),
                         user=_USER, p="gitcode")
    posts = [c for c in calls if c["method"] == "POST"]
    assert posts[0]["payload"]["due_on"] == "2026-11-30"

    calls = _transport(monkeypatch, create_resp={"number": 9002, "title": "probe",
                                                 "state": "active",
                                                 "due_on": "2026-12-11"})
    gra.create_milestone("example-user", "example-repo",
                         gra.MilestoneCreateBody(title="probe",
                                                 due_on="2026-12-11T23:59:59Z"),
                         user=_USER, p="gitcode")
    posts = [c for c in calls if c["method"] == "POST"]
    assert posts[0]["payload"]["due_on"] == "2026-12-11"


# ---------- 2. update 缺字段自动回填 ----------

def test_update_due_on_only_backfills_title_and_required_fields(monkeypatch):
    """仅传 due_on：先读回回填 title+due_on，PATCH 不再触发 400 title must not be empty。"""
    calls = _transport(monkeypatch, items=[
        {"number": 3, "title": "v1.0", "due_on": "2026-10-01", "state": "active"}])
    resp = gra.update_milestone("example-user", "example-repo", 3,
                                gra.MilestoneUpdateBody(due_on="2026-11-30"),
                                user=_USER, p="gitcode")
    patch = _patches(calls)[0]
    assert patch["payload"]["title"] == "v1.0", "title 必须读回回填"
    assert patch["payload"]["due_on"] == "2026-11-30"
    assert resp["due_on"] == "2026-11-30", "响应应回显落库后的 due_on"


def test_update_title_only_backfills_due_on(monkeypatch):
    """仅传 title：上游 PATCH 必填 due_on 同样读回回填。"""
    calls = _transport(monkeypatch, items=[
        {"number": 4, "title": "v1.0", "due_on": "2026-10-01", "state": "active"}])
    gra.update_milestone("example-user", "example-repo", 4,
                         gra.MilestoneUpdateBody(title="v1.1"),
                         user=_USER, p="gitcode")
    patch = _patches(calls)[0]
    assert patch["payload"]["title"] == "v1.1"
    assert patch["payload"]["due_on"] == "2026-10-01"


def test_update_without_title_sends_single_patch_after_readback(monkeypatch):
    """回填只增加一次 GET 回读，PATCH 仍只有一次。"""
    calls = _transport(monkeypatch, items=[
        {"number": 5, "title": "v1.0", "due_on": "2026-10-01", "state": "active"}])
    gra.update_milestone("example-user", "example-repo", 5,
                         gra.MilestoneUpdateBody(state="closed"),
                         user=_USER, p="gitcode")
    assert len(_patches(calls)) == 1
    assert _patches(calls)[0]["payload"]["state"] == "closed"
    assert _patches(calls)[0]["payload"]["title"] == "v1.0"
    assert _patches(calls)[0]["payload"]["due_on"] == "2026-10-01"


# ---------- 3. 写后读回校验 ----------

def test_create_readback_returns_persisted_due_on(monkeypatch):
    """create 响应 due_on 可能为 null；写后读回确认落库并回显非 null。"""
    _transport(monkeypatch, create_resp={"number": 9001, "title": "probe",
                                         "state": "active", "due_on": None},
               items=[{"number": 9001, "title": "probe", "state": "active",
                       "due_on": "2026-11-30"}])
    resp = gra.create_milestone("example-user", "example-repo",
                                gra.MilestoneCreateBody(title="probe",
                                                        due_on="2026-11-30"),
                                user=_USER, p="gitcode")
    assert resp["due_on"] == "2026-11-30", "读回值应覆盖上游写入响应的 null"


def test_create_errors_when_upstream_silently_ignores_due_on(monkeypatch):
    """上游 200 但 due_on 未落库 → 422 显式报错，不静默成功。"""
    _transport(monkeypatch, create_resp={"number": 9001, "title": "probe",
                                         "state": "active", "due_on": None},
               items=[{"number": 9001, "title": "probe", "state": "active",
                       "due_on": None}],
               ignore_due_on=True)
    with pytest.raises(HTTPException) as ei:
        gra.create_milestone("example-user", "example-repo",
                             gra.MilestoneCreateBody(title="probe",
                                                     due_on="2026-11-30"),
                             user=_USER, p="gitcode")
    assert ei.value.status_code == 422
    assert "due_on" in str(ei.value.detail) and "落库" in str(ei.value.detail)


def test_update_errors_when_upstream_silently_ignores_due_on(monkeypatch):
    """update 上游静默忽略 due_on → 422 显式报错。"""
    calls = _transport(monkeypatch, items=[
        {"number": 6, "title": "v1.0", "due_on": "2026-10-01", "state": "active"}],
        ignore_due_on=True)
    with pytest.raises(HTTPException) as ei:
        gra.update_milestone("example-user", "example-repo", 6,
                             gra.MilestoneUpdateBody(due_on="2026-11-30"),
                             user=_USER, p="gitcode")
    assert ei.value.status_code == 422
    assert "due_on" in str(ei.value.detail)
    assert len(_patches(calls)) == 1, "已发起 PATCH 后才做读回校验"


# ---------- 4. 契约文案 ----------

def _route_description(operation_id):
    for route in gra.router.routes:
        if getattr(route, "operation_id", None) == operation_id:
            return route.description or ""
    raise AssertionError(f"route {operation_id} not found")


def test_contract_descriptions_match_new_behavior():
    create_desc = _route_description("gitrepo_milestones_create")
    assert "due_on" in create_desc and ("REQUIRED" in create_desc or "必填" in create_desc)
    assert "YYYY-MM-DD" in create_desc
    update_desc = _route_description("gitrepo_milestones_update")
    assert "partial" in update_desc.lower() or "部分字段" in update_desc
    assert "title" in update_desc
    assert "backfill" in update_desc.lower() or "回填" in update_desc


# ---------- 5. 回读异常出口 + 文档/provider 口径一致（QA 复审） ----------

def test_readback_get_failure_returns_502_after_write(monkeypatch):
    """写已返回 200、GET 回读异常 → 整体 502（结果未知），不静默假成功。

    与 #640/#1005 写后守卫的 502 语义一致：不回滚、不降级为写入响应。
    """
    calls = _transport(monkeypatch, create_resp={"number": 9001, "title": "probe",
                                                 "state": "active"},
                       get_error=RuntimeError("upstream 502 while listing milestones"))
    with pytest.raises(HTTPException) as ei:
        gra.create_milestone("example-user", "example-repo",
                             gra.MilestoneCreateBody(title="probe",
                                                     due_on="2026-11-30"),
                             user=_USER, p="gitcode")
    assert ei.value.status_code == 502
    msg = str(ei.value.detail)
    assert "回读" in msg and "上游不可用" in msg, f"502 文案须点明回读与上游不可用: {msg}"
    assert len([c for c in calls if c["method"] == "POST"]) == 1, "写请求已发出，502 为结果未知"


def test_readback_miss_keeps_write_response_and_logs_warning(monkeypatch, caplog):
    """回读未命中（列表里没有该里程碑）→ 保留写入响应 + warning 留痕（不静默）。"""
    _transport(monkeypatch, create_resp={"number": 9001, "title": "probe",
                                        "state": "active", "due_on": "2026-11-30"},
               get_items=[{"number": 42, "title": "other", "state": "active",
                           "due_on": "2026-11-30"}])
    with caplog.at_level("WARNING"):
        resp = gra.create_milestone("example-user", "example-repo",
                                    gra.MilestoneCreateBody(title="probe",
                                                            due_on="2026-11-30"),
                                    user=_USER, p="gitcode")
    assert resp["number"] == 9001 and resp["due_on"] == "2026-11-30", \
        "未命中时保留写入响应（不伪造 422/502）"
    assert any("回读未命中" in r.message or "9001" in r.message
               for r in caplog.records), "回读未命中须留 warning 痕迹"


def test_gitee_partial_update_passthrough_no_backfill_no_readback(monkeypatch):
    """Gitee 未声明回填/读回开关：部分更新保持单次 PATCH 透传（原行为不变）。"""
    gitee = importlib.import_module("src.domains.runtime.vcs.providers.gitee")
    assert getattr(gitee, "MILESTONE_UPDATE_FULL_REQUIRED", False) is False
    assert getattr(gitee, "MILESTONE_VERIFY_READBACK", False) is False
    calls = _transport(monkeypatch, items=[
        {"number": 3, "title": "v1.0", "due_on": "2026-10-01", "state": "active"}])
    gra.update_milestone("example-user", "example-repo", 3,
                         gra.MilestoneUpdateBody(state="closed"),
                         user=_USER, p="gitee")
    assert [c["method"] for c in calls] == ["PATCH"], "Gitee 不得插入回填/读回的额外 GET"
    assert _patches(calls)[0]["payload"] == {"state": "closed"}, "Gitee 保持原样透传"


def test_docs_scope_matches_provider_flags():
    """文档口径 = 实证范围：回填限 GitCode、读回限 GitCode/GitHub，Gitee 未实证不声明。"""
    gitcode_mod = gitcode
    github = importlib.import_module("src.domains.runtime.vcs.providers.github")
    gitee = importlib.import_module("src.domains.runtime.vcs.providers.gitee")
    assert getattr(gitcode_mod, "MILESTONE_UPDATE_FULL_REQUIRED", False) is True
    assert getattr(gitcode_mod, "MILESTONE_VERIFY_READBACK", False) is True
    assert getattr(github, "MILESTONE_VERIFY_READBACK", False) is True
    assert getattr(github, "MILESTONE_UPDATE_FULL_REQUIRED", False) is False
    assert getattr(gitee, "MILESTONE_UPDATE_FULL_REQUIRED", False) is False
    assert getattr(gitee, "MILESTONE_VERIFY_READBACK", False) is False

    for path in (_DOC_OPENAPI, _DOC_HELP):
        text = path.read_text(encoding="utf-8")
        assert "GitCode/Gitee 上游 PATCH 必填" not in text, \
            f"{path.name}: Gitee 未实证 PATCH 必填约束，不得纳入声明"
        # 按空白段（含 markdown 表格整块）核对声明口径，避免被换行拆散后误判
        paras = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
        backfill_paras = [p for p in paras if "回填" in p]
        assert backfill_paras, f"{path.name}: 缺回填范围说明"
        for p in backfill_paras:
            assert "GitCode" in p, f"{path.name}: 回填范围须写明 GitCode -> {p.strip()}"
            assert "GitCode/Gitee" not in p, \
                f"{path.name}: Gitee 未实证回填，不得与 GitCode 并列声明 -> {p.strip()}"
        readback_paras = [p for p in paras if "读回" in p]
        assert any("GitCode" in p and "GitHub" in p for p in readback_paras), \
            f"{path.name}: 读回范围须写明 GitCode/GitHub"
        assert any("Gitee" in p and "未实证" in p for p in backfill_paras + readback_paras), \
            f"{path.name}: 须显式声明 Gitee 未实证范围（不得沉默省略）"
