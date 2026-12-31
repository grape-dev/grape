"""Issue #7763: skill-name + version text must not be mistaken for an Issue ref."""
from src.domains.runtime.vcs import release_guard


def test_skill_name_and_version_not_issue_ref():
    assert release_guard.first_issue_anchor("article-issue 1.9.0") is None
    assert release_guard.first_issue_ref("article-issue 1.9.0") is None
    assert release_guard.first_issue_anchor(
        "source=agent; skill=grape-skill-validator; article-issue 1.9.0") is None


def test_version_suffix_not_truncated_to_issue_number():
    assert release_guard.first_issue_anchor("issue 1.9.0") is None
    assert release_guard.first_issue_anchor("Issue #1.9.0") is None
    assert release_guard.first_issue_ref("issue 1.2 版本") is None
    assert release_guard.first_issue_ref("Issue #1.9.0") is None


def test_hyphen_boundary_before_issue_not_ref():
    assert release_guard.first_issue_anchor("article-issue 1 说明") is None
    assert release_guard.first_issue_ref("article-issue 1 说明") is None


def test_real_issue_reference_forms_still_detected():
    assert release_guard.first_issue_anchor("Issue #1 修复") == 1
    assert release_guard.first_issue_anchor("Issue #1. 已修复") == 1
    assert release_guard.first_issue_ref("Issue #1 修复") == 1
    assert release_guard.first_issue_ref("#1 修复") == 1


def test_article_issue_version_body_passes_consistency():
    body = (
        "Issue #1 反馈：source_agent=qa; skill=grape-skill-validator; "
        "article-issue 1.9.0 发布评论 409。\n"
    )
    ok, msg = release_guard.check_issue_consistency(
        task_issue=1, target_issue=1, body=body,
        operation="pulls comments create")
    assert ok, msg


def test_article_issue_version_title_passes_consistency():
    ok, msg = release_guard.check_issue_consistency(
        task_issue=7763, target_issue=7763,
        title="fix: article-issue 1.9.0 版本号误报",
        operation="pulls create")
    assert ok, msg


def test_real_cross_issue_ref_still_blocks_with_token():
    ok, msg = release_guard.check_issue_consistency(
        task_issue=7763, target_issue=7763,
        body="Issue #1 修复\n\narticle-issue 1.9.0 说明",
        operation="pulls comments create")
    assert not ok
    assert "命中 token: `Issue #1`" in msg

    ok, msg = release_guard.check_issue_consistency(
        task_issue=7763, target_issue=7763,
        title="fix: #1 wrong target", operation="pulls create")
    assert not ok
    assert "命中 token: `#1`" in msg
