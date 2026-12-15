# -*- coding: utf-8 -*-
"""Issue #6211：工作区交付分支提示按全名匹配产生假阴性。

验收口径（双口径任一命中即已交付，均不命中才报未交付）：
- 口径一：远端分支名前缀匹配 ``feat/issue-<n>``，边界取「完全相等」或「紧跟 -」，
  ``feat/issue-<n>-<slug>`` 判已交付，``feat/issue-1`` 不误配 ``feat/issue-10``；
- 口径二：关联 PR head 分支满足同一交付约定时判已交付（PR 缺失/不可核实回退口径一）；
- 两种口径均不命中才输出「未交付」提示。
"""
import json
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


class TestDeliveryBranchMatches:
    def test_exact(self):
        assert repogit._delivery_branch_matches("feat/issue-6211", "6211") is True

    def test_slug(self):
        assert repogit._delivery_branch_matches("feat/issue-6211-skip-docs", "6211") is True

    def test_adjacent_number_not_matched(self):
        assert repogit._delivery_branch_matches("feat/issue-62110", "6211") is False
        assert repogit._delivery_branch_matches("feat/issue-6211", "621") is False

    def test_other_prefix_not_matched(self):
        assert repogit._delivery_branch_matches("fix/issue-6211-skip", "6211") is False

    def test_invalid_inputs(self):
        assert repogit._delivery_branch_matches("", "6211") is False
        assert repogit._delivery_branch_matches("feat/issue-6211", "") is False
        assert repogit._delivery_branch_matches("feat/issue-6211", "abc") is False


class TestProbeRemoteBranchDoubleCriteria:
    def test_exact_present_is_true(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (True, "main", {"feat/issue-6211"}))
        assert repogit._probe_remote_branch(
            "gitcode:owner/repo", "feat/issue-6211", issue_num="6211") is True

    def test_slug_present_without_exact_is_true(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (False, "main",
                                             {"main", "feat/issue-6211-skip-docs"}))
        monkeypatch.setattr(repogit, "_probe_remote_delivery_pr_head",
                            lambda *a, **k: False)
        assert repogit._probe_remote_branch(
            "gitcode:owner/repo", "feat/issue-6211", issue_num="6211") is True

    def test_pr_head_match_is_true(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (False, "main", {"main"}))
        monkeypatch.setattr(repogit, "_probe_remote_delivery_pr_head",
                            lambda *a, **k: True)
        assert repogit._probe_remote_branch(
            "gitcode:owner/repo", "feat/issue-6211", issue_num="6211") is True

    def test_neither_criterion_is_false(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (False, "main", {"main"}))
        monkeypatch.setattr(repogit, "_probe_remote_delivery_pr_head",
                            lambda *a, **k: False)
        assert repogit._probe_remote_branch(
            "gitcode:owner/repo", "feat/issue-6211", issue_num="6211") is False

    def test_adjacent_branch_not_mismatched(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (False, "main", {"feat/issue-62110"}))
        monkeypatch.setattr(repogit, "_probe_remote_delivery_pr_head",
                            lambda *a, **k: False)
        assert repogit._probe_remote_branch(
            "gitcode:owner/repo", "feat/issue-6211", issue_num="6211") is False

    def test_pr_unverifiable_criterion_one_miss_is_none(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (False, "main", {"main"}))
        monkeypatch.setattr(repogit, "_probe_remote_delivery_pr_head",
                            lambda *a, **k: None)
        assert repogit._probe_remote_branch(
            "gitcode:owner/repo", "feat/issue-6211", issue_num="6211") is None

    def test_pr_unverifiable_but_criterion_one_hit_is_true(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (False, "main",
                                             {"main", "feat/issue-6211-skip-docs"}))
        monkeypatch.setattr(repogit, "_probe_remote_delivery_pr_head",
                            lambda *a, **k: None)
        assert repogit._probe_remote_branch(
            "gitcode:owner/repo", "feat/issue-6211", issue_num="6211") is True

    def test_unverifiable_branch_list_is_none(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (None, "main", None))
        assert repogit._probe_remote_branch(
            "gitcode:owner/repo", "feat/issue-6211", issue_num="6211") is None


class TestProbeRelatedPrHead:
    def test_matching_head_branch_is_true(self, monkeypatch):
        monkeypatch.setattr(
            "src.domains.runtime.engine.delivery_verify.find_delivery_prs",
            lambda repo_key, issue_number: (
                [{"number": 543, "head": {"ref": "feat/issue-6211-skip-docs"}}], ""))
        assert repogit._probe_remote_delivery_pr_head(
            "gitcode:owner/repo", "6211") is True

    def test_non_matching_head_branch_is_false(self, monkeypatch):
        monkeypatch.setattr(
            "src.domains.runtime.engine.delivery_verify.find_delivery_prs",
            lambda repo_key, issue_number: (
                [{"number": 543, "head": {"ref": "topic/other"}}], ""))
        assert repogit._probe_remote_delivery_pr_head(
            "gitcode:owner/repo", "6211") is False

    def test_adjacent_issue_pr_not_matched(self, monkeypatch):
        monkeypatch.setattr(
            "src.domains.runtime.engine.delivery_verify.find_delivery_prs",
            lambda repo_key, issue_number: (
                [{"number": 544, "head": {"ref": "feat/issue-62110"}}], ""))
        assert repogit._probe_remote_delivery_pr_head(
            "gitcode:owner/repo", "6211") is False

    def test_query_error_is_none(self, monkeypatch):
        monkeypatch.setattr(
            "src.domains.runtime.engine.delivery_verify.find_delivery_prs",
            lambda repo_key, issue_number: ([], "network down"))
        assert repogit._probe_remote_delivery_pr_head(
            "gitcode:owner/repo", "6211") is None


@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture(autouse=True)
def _base_patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    return git_src


def _marker(wt):
    with open(os.path.join(wt, repogit.WORKSPACE_MARKER), encoding="utf-8") as f:
        return json.load(f)


class TestWorkspaceMarkerWithSlugBranch:
    def test_slug_branch_marks_delivered_without_hint(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (False, "main",
                                             {"main", "feat/issue-6211-skip-docs"}))
        monkeypatch.setattr(repogit, "_probe_remote_delivery_pr_head",
                            lambda *a, **k: False)
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "6211",
            delivery_branch="feat/issue-6211", delivery_info=info)
        assert wt and os.path.isdir(wt)
        marker = _marker(wt)
        assert marker["branch_delivered"] is True
        assert "branch_delivered_hint" not in marker
        assert info.get("branch_delivered") is True


class TestWorkspaceMarkerWithRelatedPrHead:
    def test_pr_head_hit_marks_delivered_without_hint(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (False, "main", {"main"}))
        monkeypatch.setattr(repogit, "_probe_remote_delivery_pr_head",
                            lambda *a, **k: True)
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "6211",
            delivery_branch="feat/issue-6211", delivery_info=info)
        assert wt and os.path.isdir(wt)
        marker = _marker(wt)
        assert marker["branch_delivered"] is True
        assert "branch_delivered_hint" not in marker
        assert info.get("branch_delivered") is True

    def test_both_criteria_miss_marks_not_delivered_with_hint(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (False, "main", {"main"}))
        monkeypatch.setattr(repogit, "_probe_remote_delivery_pr_head",
                            lambda *a, **k: False)
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "6211",
            delivery_branch="feat/issue-6211", delivery_info=info)
        assert wt and os.path.isdir(wt)
        marker = _marker(wt)
        assert marker["branch_delivered"] is False
        assert "feat/issue-6211" in marker["branch_delivered_hint"]
        assert "main" in marker["branch_delivered_hint"]
        assert info.get("branch_delivered") is False

    def test_unverifiable_pr_head_marks_unverified_without_hint(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (False, "main", {"main"}))
        monkeypatch.setattr(repogit, "_probe_remote_delivery_pr_head",
                            lambda *a, **k: None)
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "6211",
            delivery_branch="feat/issue-6211", delivery_info=info)
        assert wt and os.path.isdir(wt)
        marker = _marker(wt)
        assert "branch_delivered" not in marker
        assert "branch_delivered_hint" not in marker
        assert "branch_delivered" not in info