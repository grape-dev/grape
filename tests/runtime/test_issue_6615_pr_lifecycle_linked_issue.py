from src.domains.runtime import issues_center as ic

REPO = "gitcode:org/issue6615"

_PR_292 = {
    "number": 292,
    "title": "fix(vod-cli): #175 回执写前幂等 + receipt-v1 止链判定（3.0.2）",
    "state": "closed",
    "body": "## 关联 Issue\n- #175 ...\n\n> 重建说明：原 PR #91 被关闭；参考 #143/#237。",
    "issues": None,
    "inner_issue_nums": None,
    "source_branch": "feat/issue-175-r2",
    "target_branch": "weekly-11-zhn",
}


class _FakeClient:
    def __init__(self, prs):
        self._prs = prs

    def list_prs(self, state="open", page=1, per_page=50):
        if page != 1:
            return []
        return self._prs


def _clear_dedup():
    ic._PR_PENDING_MERGE_NOTIFIED.clear()


def test_body_inline_refs_are_plain_text():
    assert ic._pr_related_issue_nums(_PR_292) == {175}


def test_body_only_refs_yield_no_association():
    pr = {"number": 292, "title": "chore: 重建", "body": "原 PR #91 被关闭，见 #143"}
    assert ic._pr_related_issue_nums(pr) == set()


def test_structured_link_wins_over_body():
    pr = {"number": 7, "title": "work", "body": "see #91",
          "issues": [{"number": 175}]}
    assert ic._pr_related_issue_nums(pr) == {175}


def test_title_self_number_is_not_a_link():
    """标题写 #<本 PR 号> 不得把 PR 关联到同号 Issue（Issue #6615 同号碰撞）。"""
    pr = {"number": 700, "title": "fix: #700 自引用", "body": "",
          "source_branch": "chore/rebuild"}
    assert ic._pr_related_issue_nums(pr) == set()


def test_same_number_structured_link_survives():
    pr = {"number": 175, "title": "feat: add skill", "body": "",
          "source_branch": "feat/issue-175"}
    assert ic._pr_related_issue_nums(pr) == {175}
    pr_issues = {"number": 175, "title": "feat: add skill", "body": "",
                 "issues": [{"number": 175}]}
    assert ic._pr_related_issue_nums(pr_issues) == {175}


def test_title_ref_unions_with_structured_link():
    pr = {"number": 700, "title": "feat: #175 需求", "body": "",
          "issues": [{"number": 175}]}
    assert ic._pr_related_issue_nums(pr) == {175}


def test_inner_issue_nums_parsed():
    pr = {"number": 7, "title": "work", "body": "",
          "inner_issue_nums": "org/repo#175,org/repo#143"}
    assert ic._pr_related_issue_nums(pr) == {175, 143}


def test_source_branch_link_recognized():
    pr = {"number": 7, "title": "chore: rebuild", "body": "原 PR #91 被关闭",
          "source_branch": "feat/issue-175"}
    assert ic._pr_related_issue_nums(pr) == {175}
    assert ic._find_open_prs_for_issue(_FakeClient([pr]), 91) == []
    assert ic._find_open_prs_for_issue(_FakeClient([pr]), 175) == [pr]


def test_find_open_prs_ignores_body_refs():
    pr = {"number": 292, "title": "fix: #175", "body": "原 PR #91 被关闭",
          "issues": None}
    matched = ic._find_open_prs_for_issue(_FakeClient([pr]), 91)
    assert matched == []
    assert ic._find_open_prs_for_issue(_FakeClient([pr]), 175) == [pr]


def test_pending_merge_dedup_is_pr_issue_keyed():
    _clear_dedup()
    try:
        assert ic._pr_pending_merge_dedup_mark(REPO, 292, 175) is False
        assert ic._pr_pending_merge_dedup_mark(REPO, 292, 175) is True
        assert ic._pr_pending_merge_dedup_mark(REPO, 292, 143) is False
        assert ic._pr_pending_merge_dedup_mark(REPO, 292, 143) is True
    finally:
        _clear_dedup()