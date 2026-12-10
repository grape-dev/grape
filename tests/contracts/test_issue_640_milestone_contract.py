"""Issue #640：issues update `milestone_id` 契约与运行时行为（里程碑假成功修复）。

- 契约层：gitcode provider `_RULES[("issues","update")]` 将 milestone_id 映射为上游 `milestone`。
- 运行时层：GitCode PATCH 必填 repo+title 自动补齐（仅传 milestone_id 不再 400）；
写后回读校验（Issue #1005/#1076：不存在 400 / 无权限 403 / 上游忽略或未落库 422，5xx 仅保留上游真实故障）；
  响应回显 milestone（并补 id）。
"""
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
    # API 层中性 payload 归一化：milestone_id=0 → None（body.milestone_id or None）
    native = gitcode.translate("issues", "update", {"milestone_id": None}, {})
    assert native == {}


def _patch_transport(monkeypatch, get_resp, patch_resp, milestones=None):
    calls = []
    state = {"n": 0}

    def fake_req(provider, method, url, token, payload=None):
        calls.append((method, url, payload))
        if method == "GET":
            # Issue #1005：milestone_id 解析会先拉全量里程碑列表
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
    """仅传 milestone_id：PATCH body 自动补 repo+title（消除上游 400），回读后响应回显 milestone。"""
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
    assert payload["milestone"] == 850012          # 上游参数名（非 milestone_id）
    assert payload["repo"] == "grape"              # PATCH 必填 repo：裸仓库名（ISSUE_BODY_REPO_BARE；全称 404 NOT_EXIST）
    assert payload["title"] == "issue title"       # PATCH 必填 title 回取回填
    assert "milestone_id" not in payload
    # 写后回读：响应回显 milestone（Id 由 url 尾部补齐）
    assert resp["milestone"]["number"] == 850012
    assert resp["milestone"]["id"] == 3


def test_update_issue_gitcode_milestone_not_found_raises_400(monkeypatch):
    """Issue #1005：里程碑不存在（列表无匹配 id/number）→ 400，且解析失败即中止，绝不发 PATCH（原值不被清空）。"""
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
    assert [c for c in calls if c[0] == "PATCH"] == []  # 解析失败即中止


def test_update_issue_gitcode_stale_milestone_ignored_raises_422(monkeypatch):
    """Issue #1005：原挂旧里程碑（number=111），新值被上游静默忽略——
    回读 number ≠ 解析出的目标 number → 422「上游忽略」（不再误用 502）。"""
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
    """审查 Minor 用例：GitCode PATCH 必填 title 回取为空 → 明确 502，而非以空串回填后被上游 400。"""
    calls = _patch_transport(
        monkeypatch,
        get_resp={"title": "", "milestone": None},
        patch_resp={"number": 640, "state": "open"},
    )
    with pytest.raises(HTTPException) as ei:
        gra.update_issue(
            "grape-dev", "grape", 640,
            gra.IssueUpdateBody(state="close"),
            # 用户级身份：state 变更对会话/agent 通道已收紧（403），
            # 本用例验证的是 title 回填与 PATCH 语义，故走用户凭据。
            user={"auth_type": "api_key", "username": "tester", "id": 1}, p="gitcode",
        )
    assert ei.value.status_code == 502
    assert "title" in ei.value.detail["message"]
    assert [c for c in calls if c[0] == "PATCH"] == []  # 补齐失败即中止，未发出 PATCH


def test_update_issue_gitcode_no_milestone_no_readback(monkeypatch):
    """不带 milestone_id：不做回读校验（无额外 GET-after-PATCH），行为保持存量。"""
    calls = _patch_transport(
        monkeypatch,
        get_resp={"title": "issue title"},
        patch_resp={"number": 640, "state": "opened"},
    )
    resp = gra.update_issue(
        "grape-dev", "grape", 640,
        gra.IssueUpdateBody(state="close"),
        # 同上：state 变更走用户级凭据，验证 PATCH/回读语义。
        user={"auth_type": "api_key", "username": "tester", "id": 1}, p="gitcode",
    )
    gets = [c for c in calls if c[0] == "GET"]
    patches = [c for c in calls if c[0] == "PATCH"]
    assert len(patches) == 1 and patches[0][2]["state"] == "close"
    assert len(gets) == 1  # 仅 title 回取这一次 GET
    assert resp == {"number": 640, "state": "opened"}


def test_update_issue_github_milestone_maps_and_verifies(monkeypatch):
    """GitHub 契约（2026-11-13 P1-full 实弹修复）：milestone_id 映射为上游 `milestone`
    字段（同名直传 milestone_id 会被上游静默忽略，200 假成功）；不做 repo/title 补齐；
    写后回读校验与 gitcode 同口径（GET 一次），一致则回显 milestone。"""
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
    assert payload == {"milestone": 7}          # 上游契约字段名（非 milestone_id）
    assert "milestone_id" not in payload
    gets = [c for c in calls if c[0] == "GET"]
    assert len(gets) == 1                       # 仅回读校验这一次 GET（无 repo/title 补齐）
    assert resp["milestone"]["number"] == 7     # 回读一致 → 回显 milestone


# ==== appended from weekly-08；语义随 Issue #1005/#1076 更新（502 → 422/400）====
def test_update_issue_gitcode_milestone_not_applied_raises_422(monkeypatch):
    """上游 200 假成功（回读 milestone 仍为空）→ 422「上游忽略」可读错误，不再静默成功；
    请求前 issue 本就无里程碑（before=None）→ 无回滚 PATCH（仅 1 次 PATCH）。"""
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
    assert len([c for c in calls if c[0] == "PATCH"]) == 1  # 无回滚 PATCH


# appended from weekly-08 的 stale-502 用例与本文件上方
# test_update_issue_gitcode_stale_milestone_ignored_raises_422 场景完全相同
# （原挂 111、新值 850012 被忽略），已由 422 版本取代，删除避免同场景双语义。
