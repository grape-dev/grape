# -*- coding: utf-8 -*-
"""Issue #5275：工作树建树基线检出把 ref 当 pathspec 传入。

验收口径（Spec rev.2）：
- 基线 ref 传给 ``git checkout --detach`` / ``git worktree add --detach`` 前，必须先
  ``rev-parse --verify --quiet <ref>^{commit}`` 解析为确定 SHA，避免 ref 不可解析时
  被 git 当作路径（``--detach does not take a path argument``）。
- ref 不可解析时先按 ``_resolve_base_branch`` 口径 fetch 一次后重试；仍失败显式走
  ``WORKTREE_STAGE_BUILD_EXCEPTION`` 并写明「基线 ref 不可解析」。
- 四形态单测：远程分支 / SHA / 非 main 默认分支 / 不可解析 ref。
- 新建 worktree、HEAD 修复重试、复用工位三条路径统一改口径。
"""
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _make_repo(path, branches=("main",)):
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-b", "main"], str(path))
    _git(["config", "user.email", "test@example.com"], str(path))
    _git(["config", "user.name", "Test User"], str(path))
    (path / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(path))
    _git(["commit", "-m", "init"], str(path))
    for br in branches:
        if br == "main":
            continue
        _git(["checkout", "-b", br], str(path))
        (path / f"{br.replace('/', '-')}.txt").write_text(br, encoding="utf-8")
        _git(["add", "-A"], str(path))
        _git(["commit", "-m", f"branch {br}"], str(path))
        _git(["checkout", "main"], str(path))
    return path


@pytest.fixture
def src_repo(tmp_path):
    return _make_repo(tmp_path / "src", branches=("weekly-mys", "zhirong"))


@pytest.fixture
def mirror(tmp_path, src_repo):
    """模拟共享裸镜：仅含 origin 远程跟踪引用（refs/remotes/origin/*）。"""
    base = tmp_path / "mirror.git"
    base.mkdir()
    _git(["init", "--bare"], str(base))
    _git(["remote", "add", "origin", str(src_repo)], str(base))
    _git(["fetch", "origin", "+refs/heads/*:refs/remotes/origin/*"], str(base))
    return base


def _src_sha(repo, ref):
    return _git(["rev-parse", ref], str(repo)).stdout.strip()


class TestResolveBaselineCommit:
    def test_remote_branch_resolves_to_sha(self, mirror, src_repo):
        expected = _src_sha(src_repo, "refs/heads/zhirong")
        sha, err = repogit._resolve_baseline_commit(str(mirror), "zhirong")
        assert err == ""
        assert sha == expected

    def test_non_main_default_branch_resolves(self, mirror, src_repo):
        expected = _src_sha(src_repo, "refs/heads/weekly-mys")
        sha, err = repogit._resolve_baseline_commit(str(mirror), "weekly-mys")
        assert err == ""
        assert sha == expected

    def test_sha_baseline_is_idempotent(self, mirror, src_repo):
        sha_in = _src_sha(src_repo, "refs/heads/main")
        sha, err = repogit._resolve_baseline_commit(str(mirror), sha_in)
        assert err == ""
        assert sha == sha_in

    def test_unresolvable_ref_reports_stable_reason(self, mirror):
        sha, err = repogit._resolve_baseline_commit(str(mirror), "does-not-exist")
        assert sha == ""
        assert "baseline ref not resolvable" in err
        assert "origin/does-not-exist" in err

    def test_unresolvable_ref_fetches_then_resolves(self, mirror, src_repo):
        # 分支在镜像抓取后才创建：本地不可解析 → helper 自行 fetch 后重试成功。
        _git(["checkout", "-b", "late"], str(src_repo))
        (src_repo / "late.txt").write_text("late", encoding="utf-8")
        _git(["add", "-A"], str(src_repo))
        _git(["commit", "-m", "late branch"], str(src_repo))
        _git(["checkout", "main"], str(src_repo))
        expected = _src_sha(src_repo, "refs/heads/late")
        sha, err = repogit._resolve_baseline_commit(str(mirror), "late")
        assert err == ""
        assert sha == expected


@pytest.fixture
def worktree_env(src_repo, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src_repo))
    return src_repo


class TestBaselineCheckoutUsesResolvedSha:
    def test_new_worktree_non_main_baseline(
            self, worktree_env, monkeypatch):
        """新建 worktree 路径：非 main 基线正确解析并 detached 检出。"""
        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: False)
        info = {}
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5275",
            work_branch="weekly-mys",
            delivery_branch="feat/issue-5275", delivery_info=info)
        assert wt and os.path.isdir(wt)
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == "HEAD"
        base_sha = _git(["rev-parse", "origin/weekly-mys"],
                        repogit.repo_base_dir("gitcode:owner/repo")).stdout.strip()
        assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == base_sha

    def test_reuse_baseline_checkout_non_main(
            self, worktree_env, monkeypatch):
        """复用工位路径：再次进入走 detached 基线检出，HEAD 与基线一致。"""
        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: False)
        wt1 = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5275", work_branch="weekly-mys",
            delivery_branch="feat/issue-5275")
        wt2 = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5275", work_branch="weekly-mys",
            delivery_branch="feat/issue-5275")
        assert wt1 == wt2
        base_sha = _git(["rev-parse", "origin/weekly-mys"],
                        repogit.repo_base_dir("gitcode:owner/repo")).stdout.strip()
        assert _git(["rev-parse", "HEAD"], wt2).stdout.strip() == base_sha

    def test_unresolvable_baseline_fails_explicitly(
            self, worktree_env, monkeypatch):
        """不可解析 ref：显式失败并写明基线 ref 不可解析，不暴露 pathspec 歧义报错。"""
        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: False)
        monkeypatch.setattr(repogit, "_resolve_base_branch",
                            lambda *a, **k: ("does-not-exist", "does-not-exist", "not_in_remote"))
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5275", work_branch="does-not-exist",
            delivery_branch="feat/issue-5275")
        assert wt is None
        failure = repogit.worktree_last_failure(
            "gitcode:owner/repo", issue_num="5275", agent_type="qa")
        assert failure
        assert failure.get("stage") == repogit.WORKTREE_STAGE_BUILD_EXCEPTION
        text = (failure.get("stderr") or "") + (failure.get("reason") or "")
        assert "baseline ref not resolvable" in text
        assert "does not take a path argument" not in text

    def test_head_repair_retry_uses_resolved_sha(
            self, worktree_env, monkeypatch):
        """HEAD 断裂自愈后重试：``--detach`` 仍传解析后的 SHA，不再回退成 ref。

        基线检出路径（qa + 远端交付分支缺失）在裸仓 HEAD 非法时，首次
        ``worktree add --detach`` 会以 ``HEAD not found below refs/heads`` 失败；
        自愈后重试必须复用 ``_baseline_sha``（Issue #5275 回归点）。
        """
        monkeypatch.setattr(repogit, "_probe_remote_branch", lambda *a, **k: False)
        base = repogit.ensure_repo_base("gitcode:owner/repo")
        monkeypatch.setattr(
            repogit, "ensure_repo_base",
            lambda repo_key, token="", issue_num=None, agent_type="",
                   work_branch="", **kw: base)
        # 把裸仓 HEAD 指到 remote-tracking ref，复现自愈前现场。
        _git(["symbolic-ref", "HEAD", "refs/remotes/origin/weekly-mys"], base)

        detach_args = []
        state = {"failed": False}
        real_run_git = repogit._run_git

        def fake_run_git(args, *a, **k):
            if (len(args) >= 5 and args[2:4] == ["worktree", "add"]
                    and "--detach" in args):
                detach_args.append(args[-1])
                if not state["failed"]:
                    state["failed"] = True
                    return subprocess.CompletedProcess(
                        ["git"], 128, "",
                        "fatal: HEAD not found below refs/heads!")
            return real_run_git(args, *a, **k)

        monkeypatch.setattr(repogit, "_run_git", fake_run_git)
        wt = repogit.ensure_issue_worktree(
            "gitcode:owner/repo", "qa", "5275", work_branch="weekly-mys",
            delivery_branch="feat/issue-5275")
        assert wt and os.path.isdir(wt)
        base_sha = _git(["rev-parse", "origin/weekly-mys"], base).stdout.strip()
        # 首次 + 自愈重试都拿到确定 SHA，且绝不回退成 ``origin/<branch>`` ref。
        assert len(detach_args) == 2
        assert all(arg == base_sha for arg in detach_args)
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == "HEAD"
        assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == base_sha
        failure = repogit.worktree_last_failure(
            "gitcode:owner/repo", issue_num="5275", agent_type="qa")
        assert failure == {}
