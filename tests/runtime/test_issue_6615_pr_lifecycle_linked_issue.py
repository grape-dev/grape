# -*- coding: utf-8 -*-
"""Issue #6615：PR 生命周期对账只认结构化关联，PR 正文 `#N` 不参与判定。

样本 PR #292 属 Issue #175，正文含「原 PR #91 被关闭」等内联引用；按旧口径
会把 #91 当成关联单，对账事件被派发到无关 Issue。这里锁定：

- 正文 `#N`（含被巡检关闭的旧 PR 号、同号 PR/Issue）不产生关联；
- 结构化 `issues` / `inner_issue_nums` / 源分支 `issue-N` 与 PR 标题 `#N` 才是关联来源；
- 同一 PR × Issue 的待合入对账通知连续扫描只留一条，不同 Issue 各一条。
"""
from src.domains.runtime import issues_center as ic

REPO = "gitcode:org/issue6615"

# PR #292 的真实形态：正文 #91/#143/#237 是背景引用，标题 #175 是本次目标。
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
    """正文 #91/#143/#237 不得进入关联集合，只取标题 #175。"""
    assert ic._pr_related_issue_nums(_PR_292) == {175}


def test_body_only_refs_yield_no_association():
    """没有结构化关联与标题引用时，正文 #91 不兜底。"""
    pr = {"number": 292, "title": "chore: 重建", "body": "原 PR #91 被关闭，见 #143"}
    assert ic._pr_related_issue_nums(pr) == set()


def test_structured_link_wins_over_body():
    """显式 issues 关联是权威来源，正文引用不叠加。"""
    pr = {"number": 7, "title": "work", "body": "see #91",
          "issues": [{"number": 175}]}
    assert ic._pr_related_issue_nums(pr) == {175}


def test_title_self_number_is_not_a_link():
    """标题写 #<本 PR 号> 属自引用，不得把终裁评论写到同号 Issue（Issue #6615）。"""
    pr = {"number": 700, "title": "fix: #700 自引用", "body": "",
          "source_branch": "chore/rebuild"}
    assert ic._pr_related_issue_nums(pr) == set()


def test_structured_same_number_is_a_link():
    """结构化关联同号是真实关联：新建仓 issue #1 / PR #1 是同一张单。"""
    pr = {"number": 700, "title": "", "body": "",
          "source_branch": "chore/rebuild", "issues": [{"number": 700}]}
    assert ic._pr_related_issue_nums(pr) == {700}


def test_branch_same_number_is_a_link():
    """源分支 `feat/issue-N` 与 PR 同号是真实关联，不按自引用剔除。"""
    pr = {"number": 700, "title": "", "body": "", "source_branch": "feat/issue-700"}
    assert ic._pr_related_issue_nums(pr) == {700}


def test_title_ref_unions_with_structured_link():
    """标题 #N 与结构化关联并集去重，不因标题重复丢关联。"""
    pr = {"number": 700, "title": "feat: #175 需求", "body": "",
          "issues": [{"number": 175}]}
    assert ic._pr_related_issue_nums(pr) == {175}


def test_inner_issue_nums_parsed():
    pr = {"number": 7, "title": "work", "body": "",
          "inner_issue_nums": "org/repo#175,org/repo#143"}
    assert ic._pr_related_issue_nums(pr) == {175, 143}


def test_source_branch_link_recognized():
    """只靠源分支 `issue-N` 关联的 PR（无 issues/标题引用）也要匹配。"""
    pr = {"number": 7, "title": "chore: rebuild", "body": "原 PR #91 被关闭",
          "source_branch": "feat/issue-175"}
    assert ic._pr_related_issue_nums(pr) == {175}
    assert ic._find_open_prs_for_issue(_FakeClient([pr]), 91) == []
    assert ic._find_open_prs_for_issue(_FakeClient([pr]), 175) == [pr]


def test_find_open_prs_ignores_body_refs():
    """扫描 open PR 时，正文提及 #91 不会让 Issue #91 匹配该 PR。"""
    pr = {"number": 292, "title": "fix: #175", "body": "原 PR #91 被关闭",
          "issues": None}
    matched = ic._find_open_prs_for_issue(_FakeClient([pr]), 91)
    assert matched == []
    assert ic._find_open_prs_for_issue(_FakeClient([pr]), 175) == [pr]


def test_pending_merge_dedup_is_pr_issue_keyed():
    """同一 PR × Issue 连续扫描只记一次；不同 Issue 各记一次。"""
    _clear_dedup()
    try:
        assert ic._pr_pending_merge_dedup_mark(REPO, 292, 175) is False
        assert ic._pr_pending_merge_dedup_mark(REPO, 292, 175) is True
        assert ic._pr_pending_merge_dedup_mark(REPO, 292, 143) is False
        assert ic._pr_pending_merge_dedup_mark(REPO, 292, 143) is True
    finally:
        _clear_dedup()