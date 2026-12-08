"""Issue #5416 复盘素材聚合纯函数回归。

锁定四件事：
1. 含 PR 的链路同时拉取 PR 评论与事件 detail（双路兜底）；
2. 缺失素材输出显式提示（缺哪类、影响哪段结论），拉取异常也转成提示；
3. 每条结论必须带素材来源，报告按来源标注；
4. 不含 PR 的链路不触碰 PR/事件拉取器（存量行为不变）。
"""
import pytest

from src.domains.runtime.review_materials import (
    CONCLUSION_SOURCE_REQUIRED,
    CONCLUSION_SOURCE_UNKNOWN,
    SOURCE_EVENT_DETAIL,
    SOURCE_ISSUE_COMMENT,
    SOURCE_ISSUE_DETAIL,
    SOURCE_PR_COMMENT,
    SOURCE_PR_DETAIL,
    SOURCE_SKILL_DOC,
    ReviewMaterialError,
    build_conclusions,
    collect_review_materials,
    render_review_report,
)


def _issue_detail():
    return {"number": 5416, "title": "复盘素材聚合", "body": "需求正文", "user": {"login": "reporter"}}


def _issue_comments():
    return [{"id": 1, "body": "[issue agent] Spec v2", "user": {"login": "issue-agent"}}]


def _pr_detail():
    return {"number": 419, "title": "feat: review material", "body": "PR 正文", "user": {"login": "coder"}}


def _pr_comments():
    return [{
        "id": 9001,
        "body": "[qa] PR 审查报告：全部问题已修复",
        "user": {"login": "qa-agent"},
    }]


def _event_detail():
    return {
        "seq": 353,
        "title": "qa a2a",
        "summary": "QA 结论一句话概要",
        "result": "完整 QA 结论",
        "payload": {"pr_number": 419},
        "agent_logs": [{"type": "tool", "data": "pulls comments list"}],
    }


_SKILLS = [{"name": "flywheel-intake", "path": "flywheel-intake/SKILL.md", "content": "拉档流程"}]


def _collect_with_pr(**overrides):
    kwargs = dict(
        repository="grape-dev/grape",
        issue_number=5416,
        pr_number=419,
        event_seq=353,
        fetch_issue_detail=_issue_detail,
        fetch_issue_comments=_issue_comments,
        fetch_pr_detail=_pr_detail,
        fetch_pr_comments=_pr_comments,
        fetch_event_detail=_event_detail,
        skill_docs=_SKILLS,
    )
    kwargs.update(overrides)
    return collect_review_materials(**kwargs)


def test_pr_chain_pulls_pr_comments_and_event_detail():
    bundle = _collect_with_pr()

    assert bundle.pr_chain is True
    assert bundle.event_seq == 353
    assert bundle.has(SOURCE_ISSUE_DETAIL)
    assert bundle.has(SOURCE_ISSUE_COMMENT)
    assert bundle.has(SOURCE_PR_DETAIL)
    assert bundle.has(SOURCE_PR_COMMENT)
    assert bundle.has(SOURCE_EVENT_DETAIL)
    assert bundle.has(SOURCE_SKILL_DOC)
    assert bundle.missing == ()

    event = bundle.items_for(SOURCE_EVENT_DETAIL)[0]
    assert event.extra["result"] == "完整 QA 结论"
    assert event.extra["agent_logs"]
    pr_comment = bundle.items_for(SOURCE_PR_COMMENT)[0]
    assert "PR 审查报告" in pr_comment.body
    assert pr_comment.source_label == "PR 评论"


def test_missing_categories_are_explicit():
    def _boom():
        raise RuntimeError("upstream 502")

    bundle = _collect_with_pr(
        fetch_issue_detail=_boom,
        fetch_issue_comments=lambda: [],
        fetch_pr_comments=lambda: [],
        fetch_event_detail=lambda: None,
        skill_docs=[],
    )
    by_source = {entry.source: entry for entry in bundle.missing}

    assert set(by_source) == {
        SOURCE_ISSUE_DETAIL, SOURCE_ISSUE_COMMENT, SOURCE_PR_COMMENT,
        SOURCE_EVENT_DETAIL, SOURCE_SKILL_DOC,
    }
    assert by_source[SOURCE_PR_COMMENT].affects == ("QA 审查结论", "代码变更讨论")
    assert "影响" in by_source[SOURCE_PR_COMMENT].message
    assert "QA 审查结论" in render_review_report(bundle)
    assert by_source[SOURCE_ISSUE_DETAIL].error.startswith("RuntimeError")
    assert "缺少" in by_source[SOURCE_EVENT_DETAIL].message


def test_no_pr_chain_does_not_touch_pr_or_event_fetchers():
    def _forbidden():
        raise AssertionError("no-PR chain must not pull PR/event materials")

    bundle = collect_review_materials(
        repository="grape-dev/grape",
        issue_number=5416,
        fetch_issue_detail=_issue_detail,
        fetch_issue_comments=_issue_comments,
        fetch_pr_detail=_forbidden,
        fetch_pr_comments=_forbidden,
        fetch_event_detail=_forbidden,
        skill_docs=_SKILLS,
    )

    assert bundle.pr_chain is False
    assert bundle.pr_number is None
    assert bundle.missing == ()
    assert bundle.has(SOURCE_ISSUE_DETAIL) and bundle.has(SOURCE_SKILL_DOC)
    assert not bundle.has(SOURCE_PR_COMMENT) and not bundle.has(SOURCE_EVENT_DETAIL)
    names = {entry.source for entry in bundle.missing}
    assert SOURCE_PR_COMMENT not in names and SOURCE_EVENT_DETAIL not in names


def test_conclusions_require_declared_sources():
    with pytest.raises(ReviewMaterialError) as exc:
        build_conclusions([{"text": "结论一"}])
    assert exc.value.code == CONCLUSION_SOURCE_REQUIRED

    with pytest.raises(ReviewMaterialError) as exc:
        build_conclusions([{"text": "结论一", "sources": ["unknown"]}])
    assert exc.value.code == CONCLUSION_SOURCE_UNKNOWN


def test_report_annotates_each_conclusion_source():
    bundle = _collect_with_pr()
    conclusions = build_conclusions([
        {"text": "QA 审查已通过", "sources": [SOURCE_PR_COMMENT, SOURCE_EVENT_DETAIL]},
        {"text": "需求背景清晰", "sources": ["issue_detail"]},
    ])

    assert conclusions[0].annotated_text == "QA 审查已通过（来源：PR 评论、事件 detail）"
    assert conclusions[1].annotated_text == "需求背景清晰（来源：issue 详情）"

    report = render_review_report(bundle, conclusions)
    assert "## 素材缺失提示" in report
    assert "无缺失素材" in report
    assert "1. QA 审查已通过（来源：PR 评论、事件 detail）" in report
    assert "2. 需求背景清晰（来源：issue 详情）" in report


def test_bundle_dict_carries_source_labels():
    payload = _collect_with_pr().to_dict()
    assert payload["pr_chain"] is True
    assert payload["sources"][SOURCE_PR_COMMENT]["present"] is True
    assert payload["sources"][SOURCE_PR_COMMENT]["items"][0]["source_label"] == "PR 评论"
    assert payload["missing"] == []