# -*- coding: utf-8 -*-
"""Issue #7145：PR 事件只按显式关联派发 Issue 阶段任务。

PR 标题/正文里的裸 ``#N`` 是同号 MR/Issue 也常见的文本引用，不能当关联身份；
关联只认声明式关键字、``/issues/N`` 链接、平台显式关联列表与 ``issue-N`` 分支。
多来源冲突时 fail-closed，返回空则 PR 事件不落 Issue 身份、不分发 Issue 阶段任务。
"""
import logging


def _pr(title, issues=None, branch="feat/x", pr_number=4002):
    return {
        "object_attributes": {
            "iid": pr_number,
            "number": pr_number,
            "title": title,
            "source_branch": branch,
        },
        "issues": issues or [],
    }


class TestPrEventExplicitIssueRef:
    def test_replaces_hash_does_not_link_issue(self):
        """① 标题「[replaces #3998]」不产生 Issue #3998 关联"""
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        assert resolve_pr_issue_id(_pr("[replaces #3998] refactor pipeline")) == ""

    def test_fixes_and_closes_still_link(self):
        """② fixes/closes 声明式关联仍正常取号"""
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        assert resolve_pr_issue_id(_pr("fix(core): fixes #282 crash")) == "#282"
        assert resolve_pr_issue_id(_pr("fix(core): closes #282 crash")) == "#282"

    def test_issue_url_links_pull_url_does_not(self):
        """③ /issues/274 关联；/pulls/274 属 PR 编号空间，不关联同号 Issue"""
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        assert resolve_pr_issue_id(_pr("see https://gitcode.com/o/r/issues/274")) == "#274"
        assert resolve_pr_issue_id(_pr("see https://gitcode.com/o/r/pulls/274")) == ""

    def test_title_own_pr_number_not_issue(self):
        """④ 标题写自身 PR 号不关联同号 Issue"""
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        assert resolve_pr_issue_id(_pr("fix: #4002 self reference", pr_number=4002)) == ""

    def test_no_explicit_link_yields_no_issue_identity(self):
        """⑤ 无显式关联时 PR 事件不落 Issue 身份，后续解析同样为空"""
        from src.domains.runtime.pipeline.event_pipeline import (
            resolve_issue_id, resolve_pr_issue_id)
        payload = _pr("chore: rebuild without association")
        assert resolve_pr_issue_id(payload) == ""
        assert resolve_issue_id(payload) == ""

    def test_conflict_fails_closed_with_log(self, caplog):
        """⑥ 多个显式关联号冲突不派发，日志含 PR 号与候选号"""
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        payload = _pr("chore: no title ref")
        payload["pull_request"] = {"body": "fixes #282, closes #274"}
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            assert resolve_pr_issue_id(payload) == ""
        assert "4002" in caplog.text
        assert "#282" in caplog.text and "#274" in caplog.text

    def test_negated_and_prefixed_words_not_declarative(self):
        """否定词/前缀词里的 fix/related 不是声明式关联"""
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        assert resolve_pr_issue_id(_pr("does not fix #282")) == ""
        assert resolve_pr_issue_id(_pr("unfixed #5")) == ""
        assert resolve_pr_issue_id(_pr("prefixes #5")) == ""
        assert resolve_pr_issue_id(_pr("unrelated #5")) == ""

    def test_chinese_negation_not_declarative(self):
        """中文否定词（不/未/没有）紧邻关键字不是声明式关联"""
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        assert resolve_pr_issue_id(_pr("不关联 #5")) == ""
        assert resolve_pr_issue_id(_pr("不修复 #5")) == ""
        assert resolve_pr_issue_id(_pr("未修复 #5")) == ""
        assert resolve_pr_issue_id(_pr("没有关闭 #5")) == ""

    def test_branch_conflict_logs_and_remains_authoritative(self, caplog):
        """分支号作为结构化关联直接绑定（Issue #7267 收紧）。

        PR #4096 后分支名 issue-N 属结构化信号，唯一命中即返回，
        不再与标题文本交叉校验冲突（标题 #N 只是文本引用）。
        """
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        payload = _pr("fix: fixes #274", branch="feat/issue-282")
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            assert resolve_pr_issue_id(payload) == "#282"


class TestStageRoutingConflict:
    def test_conflict_does_not_fall_back_to_issue_router(self, monkeypatch):
        """冲突时阶段路由不再经 resolve_issue_id 取单条 issues 重新派发"""
        import src.api.session_store as ss
        import src.domains.runtime.pipeline.event_pipeline as ep

        seen = []
        monkeypatch.setattr(ss, "get_issue_stage_read",
                            lambda rk, iid: seen.append(iid) or (
                                {"stage": "qa", "owner_agent": "qa"}, False))
        payload = _pr("fix: fixes #282", issues=[{"number": 274}])
        assert ep._resolve_issue_stage_agent(
            "gitcode:o/r", "pull_request_updated", payload, "") == ""
        assert seen == []


class TestMergedAttributionOutOfScope:
    def test_merged_title_bare_number_kept(self, monkeypatch):
        """合入标题的裸号归因不变（Spec 收紧只作用于 PR 事件取号）"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        monkeypatch.setattr(ep, "_merged_issue_exists", lambda *a, **k: True)
        payload = {
            "object_attributes": {"iid": 3782, "title": "PR for #282"},
            "issues": [{"number": 999}],
        }
        assert ep.resolve_merged_issue_id(payload, "gitcode:o/r", "") == "#282"


class TestBareHashAttribution:
    def test_event_store_bare_hash_not_issue(self):
        from src.domains.runtime.event_store import _extract_issue_id_from_text
        assert _extract_issue_id_from_text("[replaces #3998]") == ""
        assert _extract_issue_id_from_text("/issues/274") == "#274"
        assert _extract_issue_id_from_text("/pulls/274") == ""
        assert _extract_issue_id_from_text("/merge_requests/274") == ""