# -*- coding: utf-8 -*-
"""Issue #6267：归并通知应标注目标整合单所属仓库全名。

覆盖验收标准：
- 归并/关联目标单的正文引用为全限定 `owner/repo#number`；
- 结构化候选字段携带 `repo_key`，接收侧可按 repo 限定查询，避免同名占位单误判；
- 同一编号在不同仓库必须消歧为不同 `ref`/`repo`（跨仓归并模板回归）；
- `run_a2a_dispatch` 经真实 guard / candidate_reader 链路归并（folded）时把全限定
  引用透传给接收侧。
"""
from src.api import a2a_dispatch as dispatch_mod
from src.api import a2a_dispatch_guard as guard
from _a2a_root_cause_helpers import _reader, _feedback_body


def test_candidate_view_issue_carries_repo_qualified_ref():
    view = guard._candidate_view("issue", 4278, "标题", "same", [],
                                 repo_key="gitcode:owner/repo")
    assert view["ref"] == "owner/repo#4278", view
    assert view["repo_key"] == "gitcode:owner/repo", view
    assert view["repo"] == "owner/repo", view


def test_candidate_view_pr_carries_repo_qualified_ref():
    view = guard._candidate_view("pr", 1997, "标题", "same", [],
                                 repo_key="gitcode:owner/repo")
    assert view["ref"] == "PR owner/repo#1997", view
    assert view["repo_key"] == "gitcode:owner/repo", view
    assert view["repo"] == "owner/repo", view


def test_candidate_view_without_repo_keeps_legacy_ref():
    issue = guard._candidate_view("issue", 4278, "标题", "same", [], repo_key="")
    pr = guard._candidate_view("pr", 1997, "标题", "same", [], repo_key="")
    assert issue["ref"] == "#4278", issue
    assert pr["ref"] == "PR #1997", pr
    assert issue["repo_key"] == ""
    assert pr["repo_key"] == ""


def test_merge_duplicate_carries_repo_key_and_full_ref():
    reader = _reader(
        siblings=[{"number": 4278,
                   "title": "[user feedback][410] coding-cli 注入基址 301/HTML",
                   "body": _feedback_body(n=410)}],
        title="[user feedback][402] coding-cli 注入基址 301/HTML",
        body=_feedback_body())
    info = guard.find_inflight_root_cause_duplicate(
        "gitcode:owner/repo6267", "6267", "coding", candidate_reader=reader)
    assert info["verdict"] == "merge", info
    dup = info["duplicate"]
    assert dup["number"] == 4278, dup
    assert dup["repo_key"] == "gitcode:owner/repo6267", dup
    assert dup["repo"] == "owner/repo6267", dup
    assert dup["ref"] == "owner/repo6267#4278", dup


def test_same_number_in_different_repos_disambiguated():
    """跨仓归并模板回归：同名编号在不同 repo 必须得到不同 ref/repo。"""
    siblings = [{"number": 4278,
                 "title": "[user feedback][410] coding-cli 注入基址 301/HTML",
                 "body": _feedback_body(n=410)}]
    reader_a = _reader(
        siblings=siblings,
        title="[user feedback][402] coding-cli 注入基址 301/HTML",
        body=_feedback_body())
    reader_b = _reader(
        siblings=siblings,
        title="[user feedback][402] coding-cli 注入基址 301/HTML",
        body=_feedback_body())
    info_a = guard.find_inflight_root_cause_duplicate(
        "gitcode:owner/repo-alpha", "6267", "coding", candidate_reader=reader_a)
    info_b = guard.find_inflight_root_cause_duplicate(
        "gitcode:owner/repo-beta", "6267", "coding", candidate_reader=reader_b)
    dup_a, dup_b = info_a["duplicate"], info_b["duplicate"]
    assert dup_a["number"] == dup_b["number"] == 4278
    assert dup_a["repo"] == "owner/repo-alpha", dup_a
    assert dup_b["repo"] == "owner/repo-beta", dup_b
    assert dup_a["ref"] == "owner/repo-alpha#4278", dup_a
    assert dup_b["ref"] == "owner/repo-beta#4278", dup_b
    assert dup_a["ref"] != dup_b["ref"], (dup_a, dup_b)


def test_related_candidates_carry_repo_qualified_ref(monkeypatch):
    """verdict=related 的潜在关联引用同样全限定（真实 candidate_reader 驱动）。"""
    monkeypatch.setattr(guard, "_annotate_potential_related",
                        lambda *a, **k: "")
    reader = _reader(
        siblings=[{"number": 4279,
                   "title": "coding-cli 注入基址排障（另一条反馈）",
                   "body": _feedback_body(skill="grape-skill-coding",
                                          category="bug", n=411)}],
        title="[user feedback][402] coding-cli 注入基址 301/HTML",
        body=_feedback_body())
    info = guard.guard_inflight_root_cause_dispatch(
        "gitcode:owner/repo6267", "6267", "coding",
        skill_name="implementation", candidate_reader=reader)
    assert info["verdict"] == "related", info
    rel = info["related_issues"][0]
    assert rel["number"] == 4279, rel
    assert rel["repo_key"] == "gitcode:owner/repo6267", rel
    assert rel["repo"] == "owner/repo6267", rel
    assert rel["ref"] == "owner/repo6267#4279", rel


def test_run_a2a_dispatch_folded_response_reports_repo_qualified_target(monkeypatch):
    """经真实 guard/_candidate_view 链路（只替换候选数据源）验证 folded 透传。"""
    guard._ROOT_CAUSE_CACHE.clear()
    monkeypatch.setattr(
        guard, "_fetch_inflight_root_cause_candidates",
        lambda *a, **k: {
            "title": "[user feedback][402] coding-cli 注入基址 301/HTML",
            "body": _feedback_body(),
            "open_prs": [{"number": 1997,
                          "title": "[coding-cli] 注入基址 301/HTML 修复",
                          "body": "source=agent，skill=grape-skill-coding，"
                                  "category=workflow coding-cli 注入基址 301"}],
            "siblings": [],
        })
    monkeypatch.setattr(
        "src.api.event_store.find_terminal_event_replay", lambda *a, **k: {})
    monkeypatch.setattr("src.api.event_store.is_event_reissue", lambda *a, **k: False)
    resp = dispatch_mod.run_a2a_dispatch(
        "gitcode:owner/repo", 0, "coding",
        {"payload": {"issue_number": "6267"}},
        skill_name="implementation", issue_number="6267")
    assert resp["status"] == "skipped", resp
    assert resp["skipped"] == "duplicate_root_cause", resp
    assert resp["folded"] is True
    assert resp["duplicate"]["kind"] == "pr", resp
    assert resp["duplicate"]["repo_key"] == "gitcode:owner/repo", resp
    assert resp["duplicate"]["repo"] == "owner/repo", resp
    assert resp["duplicate"]["ref"] == "PR owner/repo#1997", resp
    assert "PR owner/repo#1997" in resp["reason"], resp