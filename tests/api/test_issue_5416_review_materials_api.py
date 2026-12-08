"""Issue #5416 复盘素材聚合入口接线回归。

覆盖平台统一入口 `POST /api/git-repo/{owner}/{repo}/review-materials` 的接线：
含 PR 时双路拉取、缺失显式提示、结论来源标注，以及无 PR 时存量行为不变。
"""
import pytest
from fastapi import HTTPException

import src.api.git_repo_api as G
from src.domains.runtime.routes import events as events_routes

_USER = {"id": "1", "auth_type": "session", "repo_key": "gitcode:grape-dev/grape"}


def _body(**overrides):
    data = {
        "issue_number": 5416,
        "pr_number": 419,
        "skills": [{"name": "flywheel-intake", "path": "flywheel-intake/SKILL.md",
                    "content": "拉档流程"}],
        "conclusions": [{"text": "QA 审查已通过", "sources": ["pr_comment", "event_detail"]}],
    }
    data.update(overrides)
    return G.ReviewMaterialsBody(**data)


@pytest.fixture
def vcs(monkeypatch):
    calls = []

    def _fake_vcs_req(provider, method, url, token, body=None):
        calls.append(url)
        if "/pulls/419" in url:
            return {"number": 419, "title": "feat: review", "body": "PR 正文", "user": {"login": "coder"}}
        if "/issues/5416" in url:
            return {"number": 5416, "title": "复盘素材聚合", "body": "需求正文", "user": {"login": "reporter"}}
        return {}

    monkeypatch.setattr(G, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(G, "_vcs_req", _fake_vcs_req)
    monkeypatch.setattr(
        G, "_fetch_all_issue_comments",
        lambda owner, repo, number, token, p: ([{"id": 1, "body": "[issue agent] Spec v2",
                                                "user": {"login": "issue-agent"}}], False))
    monkeypatch.setattr(
        G, "_fetch_pull_comments",
        lambda p, owner, repo, number, token: [{"id": 9001, "body": "[qa] PR 审查报告",
                                                "user": {"login": "qa-agent"}}])
    monkeypatch.setattr(G, "_discover_review_event_seq", lambda repo_key, issue, pr: 353)
    return calls


def test_pr_chain_pulls_dual_path_and_annotates_sources(vcs, monkeypatch):
    monkeypatch.setattr(
        events_routes, "get_event_detail",
        lambda seq, user: {"seq": seq, "result": "完整 QA 结论", "payload": {"pr_number": 419},
                           "agent_logs": [{"type": "tool", "data": "pulls comments list"}]})

    payload = G.collect_review_materials_endpoint("grape-dev", "grape", _body(), user=_USER, p="gitcode")

    assert payload["pr_chain"] is True
    assert payload["event_seq"] == 353
    assert payload["sources"]["pr_comment"]["present"] is True
    assert payload["sources"]["event_detail"]["present"] is True
    assert payload["sources"]["event_detail"]["items"][0]["extra"]["agent_logs"]
    assert payload["missing"] == []
    assert payload["conclusions"][0]["annotated_text"] == "QA 审查已通过（来源：PR 评论、事件 detail）"
    assert "（来源：PR 评论、事件 detail）" in payload["report_markdown"]
    assert any("/pulls/419/comments" in url for url in vcs) or any("/pulls/419" in url for url in vcs)


def test_missing_materials_are_visible_in_response(vcs, monkeypatch):
    monkeypatch.setattr(G, "_fetch_pull_comments", lambda *a, **k: [])
    monkeypatch.setattr(events_routes, "get_event_detail", lambda seq, user: None)

    payload = G.collect_review_materials_endpoint(
        "grape-dev", "grape", _body(skills=[], conclusions=[]), user=_USER, p="gitcode")

    missing = {one["source"] for one in payload["missing"]}
    assert {"pr_comment", "event_detail", "skill_doc"} <= missing
    assert "缺少 PR 评论素材" in payload["report_markdown"]
    assert "影响：QA 审查结论" in payload["report_markdown"]


def test_no_pr_chain_keeps_legacy_behavior(vcs, monkeypatch):
    def _forbidden(*a, **k):
        raise AssertionError("no-PR chain must not pull PR/event materials")

    monkeypatch.setattr(G, "_fetch_pull_comments", _forbidden)
    monkeypatch.setattr(events_routes, "get_event_detail", _forbidden)
    monkeypatch.setattr(G, "_discover_review_event_seq", _forbidden)

    payload = G.collect_review_materials_endpoint(
        "grape-dev", "grape",
        _body(pr_number=None, conclusions=[]),
        user=_USER, p="gitcode")

    assert payload["pr_chain"] is False
    assert payload["pr_number"] is None
    missing = {one["source"] for one in payload["missing"]}
    assert "pr_comment" not in missing and "event_detail" not in missing
    assert payload["sources"]["issue_detail"]["present"] is True
    assert payload["sources"]["skill_doc"]["present"] is True


def test_conclusion_without_source_is_rejected(vcs):
    with pytest.raises(HTTPException) as exc:
        G.collect_review_materials_endpoint(
            "grape-dev", "grape",
            _body(conclusions=[{"text": "无来源结论"}]),
            user=_USER, p="gitcode")
    assert exc.value.status_code == 400
    assert exc.value.detail["error_code"] == "CONCLUSION_SOURCE_REQUIRED"


def test_unknown_conclusion_source_is_rejected(vcs):
    with pytest.raises(HTTPException) as exc:
        G.collect_review_materials_endpoint(
            "grape-dev", "grape",
            _body(conclusions=[{"text": "结论", "sources": ["ghost"]}]),
            user=_USER, p="gitcode")
    assert exc.value.status_code == 400
    assert exc.value.detail["error_code"] == "CONCLUSION_SOURCE_UNKNOWN"