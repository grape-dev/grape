import json
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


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


class TestProbeRemoteBranch:
    def test_present(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (True, "main", {"feat/issue-1"}))
        assert repogit._probe_remote_branch("gitcode:owner/repo", "feat/issue-1") is True

    def test_absent(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (False, "main", {"main"}))
        assert repogit._probe_remote_branch("gitcode:owner/repo", "feat/issue-1") is False

    def test_unverifiable_is_none(self, monkeypatch):
        monkeypatch.setattr(repogit, "_classify_work_branch",
                            lambda *a, **k: (None, "main", None))
        assert repogit._probe_remote_branch("gitcode:owner/repo", "feat/issue-1") is None

    def test_probe_exception_is_none(self, monkeypatch):
        def _boom(*a, **k):
            raise RuntimeError("network down")
        monkeypatch.setattr(repogit, "_classify_work_branch", _boom)
        assert repogit._probe_remote_branch("gitcode:owner/repo", "feat/issue-1") is None


class TestQaRemoteBranchMissing:
    def test_missing_checks_out_baseline_and_marks_not_delivered(self, monkeypatch, git_src):
        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: False)
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5139",
            delivery_branch="feat/issue-5139", delivery_info=info)
        assert wt and os.path.isdir(wt)
        br = _git(["rev-parse", "--abbrev-ref", "HEAD"], wt)
        assert br.stdout.strip() == "HEAD", br.stdout
        base_sha = _git(["rev-parse", "origin/main"],
                        repogit.repo_base_dir("gitcode:owner/repo")).stdout.strip()
        head_sha = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        assert head_sha == base_sha
        assert _git(["show-ref", "--verify", "--quiet", "refs/heads/feat/issue-5139"],
                    repogit.repo_base_dir("gitcode:owner/repo")).returncode != 0
        marker = _marker(wt)
        assert marker["branch_delivered"] is False
        assert "feat/issue-5139" in marker["branch_delivered_hint"]
        assert "main" in marker["branch_delivered_hint"]
        assert info.get("branch_delivered") is False
        assert "feat/issue-5139" in info.get("branch_delivered_hint", "")

    def test_missing_is_reused_without_placeholder(self, monkeypatch):
        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: False)
        wt1 = repogit.ensure_issue_worktree("gitcode:owner/repo", "qa", "5139")
        wt2 = repogit.ensure_issue_worktree("gitcode:owner/repo", "qa", "5139")
        assert wt1 == wt2
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt2).stdout.strip() == "HEAD"
        assert _marker(wt2)["branch_delivered"] is False

    def test_missing_env_keys_exposed(self, monkeypatch):
        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: False)
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5139",
            delivery_branch="feat/issue-5139", delivery_info=info)
        env = repogit._build_qa_delivery_env(
            {}, "gitcode:owner/repo", "5139", wt, delivery_info=info)
        assert env[repogit.BRANCH_DELIVERED_ENV] == "false"
        assert "feat/issue-5139" in env[repogit.BRANCH_DELIVERED_HINT_ENV]


class TestQaRemoteBranchPresent:
    def test_present_keeps_issue_branch(self, monkeypatch):
        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: True)
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5139",
            delivery_branch="feat/issue-5139", delivery_info=info)
        assert wt
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == "feat/issue-5139"
        assert _marker(wt)["branch_delivered"] is True
        assert info.get("branch_delivered") is True
        env = repogit._build_qa_delivery_env(
            {}, "gitcode:owner/repo", "5139", wt, delivery_info=info)
        assert repogit.BRANCH_DELIVERED_ENV not in env, "存在交付分支时不应注入未交付标记"

    def test_unverifiable_follows_original_flow(self, monkeypatch):
        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: None)
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5139", delivery_branch="feat/issue-5139")
        assert wt
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == "feat/issue-5139"


class TestCodingNotProbed:
    def test_coding_still_creates_issue_branch(self, monkeypatch):
        called = []
        monkeypatch.setattr(repogit, "_probe_remote_branch",
                            lambda *a, **k: called.append(a) or False)
        wt = repogit.ensure_issue_worktree("gitcode:owner/repo", "coding", "5139")
        assert wt
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == "feat/issue-5139"
        assert called == [], "coding 自身分支尚待推送，不应做远端存在性探测"


class TestBuildQaDeliveryEnvBranchFlag:
    def test_no_flag_keeps_four_key_contract(self):
        out = repogit._build_qa_delivery_env(
            {}, "gitcode:owner/repo", "5139", "/tmp/qa",
            delivery_info={"sha": "a" * 40, "aligned": True, "reason": "aligned"})
        assert set(out) == set(repogit.QA_DELIVERY_ENV_KEYS)

    def test_false_flag_adds_keys(self):
        out = repogit._build_qa_delivery_env(
            {}, "gitcode:owner/repo", "5139", "/tmp/qa",
            delivery_info={"branch_delivered": False,
                           "branch_delivered_hint": "feat/issue-5139 missing"})
        assert out[repogit.BRANCH_DELIVERED_ENV] == "false"
        assert out[repogit.BRANCH_DELIVERED_HINT_ENV] == "feat/issue-5139 missing"

class TestQaPrDimensionProbe:

    def test_pr_dimension_probes_delivery_branch_not_pr_branch(self, monkeypatch, git_src):
        init_sha = _git(["rev-parse", "HEAD"], str(git_src)).stdout.strip()
        probed = []

        def _probe(repo_key, branch, token="", **k):
            probed.append(branch)
            return True

        monkeypatch.setattr(repogit, "_probe_remote_branch", _probe)
        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
            "sha": init_sha, "ref": "feat/issue-5139", "reason": ""})
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5139",
            pr_number="2648", delivery_branch="feat/issue-5139",
            delivery_info=info)
        assert wt
        assert "/pr-2648/qa" in wt.replace(os.sep, "/"), wt
        assert probed == ["feat/issue-5139"], "探测必须用交付分支，不能用 PR 维度工位分支"
        assert "feat/issue-5139-pr-2648" not in probed
        marker = _marker(wt)
        assert marker["branch_delivered"] is True
        assert "branch_delivered_hint" not in marker
        env = repogit._build_qa_delivery_env(
            {}, "gitcode:owner/repo", "5139", wt, delivery_info=info)
        assert repogit.BRANCH_DELIVERED_ENV not in env

    def test_pr_dimension_missing_no_pr_branch_false_positive(self, monkeypatch, git_src):
        init_sha = _git(["rev-parse", "HEAD"], str(git_src)).stdout.strip()

        def _probe(repo_key, branch, token="", **k):
            return branch == "feat/issue-5139"

        monkeypatch.setattr(repogit, "_probe_remote_branch", _probe)
        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
            "sha": init_sha, "ref": "feat/issue-5139", "reason": ""})
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5139",
            pr_number="2648", delivery_branch="feat/issue-5139",
            delivery_info=info)
        assert wt
        marker = _marker(wt)
        assert marker["branch_delivered"] is True
        assert "branch_delivered_hint" not in marker
        assert info.get("branch_delivered") is True
        env = repogit._build_qa_delivery_env(
            {}, "gitcode:owner/repo", "5139", wt, delivery_info=info)
        assert repogit.BRANCH_DELIVERED_ENV not in env


class TestDeliveryStateConsistency:

    def test_missing_branch_but_aligned_to_pr_head_is_delivered(
            self, monkeypatch, git_src):
        init_sha = _git(["rev-parse", "HEAD"], str(git_src)).stdout.strip()
        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: False)
        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
            "sha": init_sha, "ref": "feat/issue-5139", "reason": ""})
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5139",
            pr_number="2648", delivery_branch="feat/issue-5139",
            delivery_info=info)
        assert wt
        assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == init_sha
        assert info.get("aligned") is True
        marker = _marker(wt)
        assert marker["branch_delivered"] is True
        assert "branch_delivered_hint" not in marker
        env = repogit._build_qa_delivery_env(
            {}, "gitcode:owner/repo", "5139", wt, delivery_info=info)
        assert repogit.BRANCH_DELIVERED_ENV not in env
        assert env["GRAPE_DELIVERY_SHA"] == init_sha

    def test_missing_branch_and_unaligned_keeps_false_without_sha(
            self, monkeypatch, git_src):
        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: False)
        monkeypatch.setattr(repogit, "resolve_delivery_sha",
                            lambda *a, **k: ("", "missing"))
        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
            "sha": "", "ref": "", "reason": "pr_query_failed: upstream 500"})
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5139",
            pr_number="2648", delivery_branch="feat/issue-5139",
            delivery_info=info)
        assert wt
        marker = _marker(wt)
        assert marker["branch_delivered"] is False
        assert "feat/issue-5139" in marker["branch_delivered_hint"]
        br = _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip()
        assert br == "HEAD"
        env = repogit._build_qa_delivery_env(
            {}, "gitcode:owner/repo", "5139", wt, delivery_info=info)
        assert env[repogit.BRANCH_DELIVERED_ENV] == "false"
        assert env["GRAPE_DELIVERY_SHA"] == ""
        assert repogit.BRANCH_DELIVERED_HINT_ENV in env

    def test_missing_branch_ignores_stale_origin_ref(self, monkeypatch, git_src):
        _git(["checkout", "-b", "feat/issue-5139"], str(git_src))
        (git_src / "a.txt").write_text("stale", encoding="utf-8")
        _git(["commit", "-am", "stale branch commit"], str(git_src))
        stale_sha = _git(["rev-parse", "HEAD"], str(git_src)).stdout.strip()
        _git(["checkout", "main"], str(git_src))
        base_sha = _git(["rev-parse", "HEAD"], str(git_src)).stdout.strip()

        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: False)
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5139",
            delivery_branch="feat/issue-5139", delivery_info=info)
        assert wt
        assert repogit.resolve_delivery_sha(
            repogit.repo_base_dir("gitcode:owner/repo"), "feat/issue-5139")[0] == stale_sha
        head_sha = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        assert head_sha == base_sha, head_sha
        assert head_sha != stale_sha
        assert _marker(wt)["branch_delivered"] is False

    def test_env_never_reports_false_with_valid_sha(self):
        out = repogit._build_qa_delivery_env(
            {}, "gitcode:owner/repo", "5139", "/tmp/qa",
            delivery_info={"sha": "a" * 40, "aligned": True, "reason": "aligned",
                           "branch_delivered": False,
                           "branch_delivered_hint": "feat/issue-5139 missing"})
        assert repogit.BRANCH_DELIVERED_ENV not in out
        assert out["GRAPE_DELIVERY_SHA"] == "a" * 40


class TestReusedInspectorBaselineCheckout:

    def test_reused_worktree_forces_baseline_checkout_when_branch_missing(
            self, monkeypatch, git_src):
        _git(["checkout", "-b", "feat/issue-5139"], str(git_src))
        (git_src / "a.txt").write_text("delivered", encoding="utf-8")
        _git(["commit", "-am", "delivery"], str(git_src))
        delivery_sha = _git(["rev-parse", "HEAD"], str(git_src)).stdout.strip()
        _git(["checkout", "main"], str(git_src))
        base_sha = _git(["rev-parse", "HEAD"], str(git_src)).stdout.strip()

        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: True)
        wt1 = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5139",
            delivery_branch="feat/issue-5139", delivery_sha=delivery_sha)
        assert wt1
        assert _git(["rev-parse", "HEAD"], wt1).stdout.strip() == delivery_sha
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt1).stdout.strip() == "HEAD"

        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: False)
        info = {}
        wt2 = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5139",
            delivery_branch="feat/issue-5139", delivery_info=info)
        assert wt1 == wt2
        head_sha = _git(["rev-parse", "HEAD"], wt2).stdout.strip()
        assert head_sha == base_sha, head_sha
        assert head_sha != delivery_sha
        marker = _marker(wt2)
        assert marker["branch_delivered"] is False
        assert "main" in marker["branch_delivered_hint"]


class TestBranchPresentButHeadUnverified:

    def test_pr_query_failed_marks_aligned_false_and_degraded_unverified(
            self, monkeypatch, git_src):
        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: True)
        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
            "sha": "", "ref": "", "reason": "pr_query_failed: upstream 500"})
        monkeypatch.setattr(repogit, "resolve_delivery_sha",
                            lambda *a, **k: ("", "missing"))
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5139",
            pr_number="2648", delivery_branch="feat/issue-5139",
            delivery_info=info)
        assert wt
        marker = _marker(wt)
        assert marker["branch_delivered"] is True
        assert marker["branch_delivered_aligned"] is False
        assert marker["branch_delivered_head_check"] == "degraded_unverified"
        assert info.get("head_check") == "degraded_unverified"
        assert info.get("aligned") is False
        env = repogit._build_qa_delivery_env(
            {}, "gitcode:owner/repo", "5139", wt, delivery_info=info)
        assert env["GRAPE_DELIVERY_SHA"] == ""
        assert env["GRAPE_DELIVERY_HEAD_CHECK"] == "degraded_unverified"
        assert repogit.BRANCH_DELIVERED_ENV not in env
