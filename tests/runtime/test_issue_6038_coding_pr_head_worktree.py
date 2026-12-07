# -*- coding: utf-8 -*-
"""Issue #6038：PR 触发的 coding 优化任务 worktree 必须锚定被审 PR head。

背景：平台给 PR 维度 coding 工位新建 `feat/issue-<n>-pr-<p>` 并停在基线 tip，
PR head 实际另有提交，Agent 必须自行 checkout+reset 才能开工。修复后：

1. 派发侧把 `pull_request.head.sha` / `head.ref` 注入任务 env
   （`GRAPE_REVIEW_HEAD_SHA` / `GRAPE_REVIEW_HEAD_REF`），coding 与 qa 同源；
2. 物化层对 PR 维度 coding 工位按 head.sha fetch + reset --hard，就绪后
   `HEAD == head.sha`（本地分支仍是 PR 维度派生名，供继续提交）；
3. 无 PR 的单仓 Issue 工位行为不变（仍基于基线创建）；
4. 无法刷新 / HEAD 不一致在非只读场景显式失败（fail-closed，#3482/#2245）。

跑法：``python3 -m pytest -q tests/runtime/test_issue_6038_coding_pr_head_worktree.py``
"""
from __future__ import annotations

import glob
import inspect
import os
import subprocess

import pytest

from src.domains.runtime.engine import agent, direct_executor, repogit

RK = "gitcode:owner/repo"
ISSUE = "6038"
PR = "489"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _commit(src, name, content):
    (src / name).write_text(content, encoding="utf-8")
    assert _git(["add", name], str(src)).returncode == 0
    r = _git(["commit", "-m", f"add {name}"], str(src))
    assert r.returncode == 0, r.stderr
    return _git(["rev-parse", "HEAD"], str(src)).stdout.strip()


def _branch_commit(src, branch, name, content):
    if _git(["rev-parse", "--verify", "--quiet", branch], str(src)).returncode != 0:
        _git(["checkout", "-b", branch], str(src))
    else:
        _git(["checkout", branch], str(src))
    sha = _commit(src, name, content)
    _git(["checkout", "main"], str(src))
    return sha


@pytest.fixture
def src_repo(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    assert _git(["init", "-b", "main"], str(src)).returncode == 0
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(["add", "-A"], str(src))
    assert _git(["commit", "-m", "init"], str(src)).returncode == 0
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    repogit.clear_worktree_failure()
    yield src
    repogit.clear_worktree_failure()


def _head(wt):
    return repogit.worktree_head_sha(wt)


def _branch(wt):
    return _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip()


def test_coding_pr_worktree_lands_on_pr_head_sha(src_repo):
    """验收 1：已有 PR 提交的 coding 工位就绪后 HEAD == PR head.sha。"""
    base_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    pr_head = _branch_commit(src_repo, "feat/pr", "pr.txt", "pr change\n")
    wt = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
        delivery_sha=pr_head, delivery_ref="feat/pr")
    assert wt
    assert _head(wt) == pr_head
    # 不破坏 PR 维度本地分支（#3375）：仍在 feat/issue-N-pr-P，可继续提交/推送
    assert _branch(wt) == f"feat/issue-{ISSUE}-pr-{PR}"
    assert _git(["merge-base", "--is-ancestor", base_sha, pr_head],
                str(src_repo)).returncode == 0


def test_coding_pr_worktree_resolves_head_from_pulls_get(src_repo, monkeypatch):
    """派发只带 pr_number 时，物化层从 pulls get 补取 head.sha 并对齐。"""
    pr_head = _branch_commit(src_repo, "feat/pr", "pr2.txt", "v2\n")
    calls = []

    def _fake_pr_head(repo_key, pr_number, token=""):
        calls.append((repo_key, str(pr_number)))
        return {"sha": pr_head, "ref": "feat/pr", "reason": ""}

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake_pr_head)
    wt = repogit.ensure_issue_worktree(RK, "coding", ISSUE, pr_number=PR,
                                       author_pr_head=True)
    assert _head(wt) == pr_head
    assert calls == [(RK, PR)]


def test_coding_pr_worktree_reuses_and_realigns_new_head(src_repo):
    """复用同一 PR 工位时，新一轮 head sha 仍能同步（不得停留在上一轮提交）。"""
    first = _branch_commit(src_repo, "feat/pr", "p1.txt", "1\n")
    wt = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
        delivery_sha=first, delivery_ref="feat/pr")
    assert _head(wt) == first
    second = _branch_commit(src_repo, "feat/pr", "p2.txt", "2\n")
    wt2 = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
        delivery_sha=second, delivery_ref="feat/pr")
    assert wt2 == wt
    assert _head(wt2) == second


def test_coding_pr_unrefreshable_head_fails_closed(src_repo):
    """验收 3：head sha 不可 fetch（非只读）→ 显式失败，不静默停在基线。"""
    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit.ensure_issue_worktree(
            RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
            delivery_sha="0" * 40, delivery_ref="no-such-branch")
    assert ei.value.reason == "delivery_head_unrefreshable"


def test_coding_pr_unresolved_head_fails_closed(src_repo, monkeypatch):
    """pulls get 抖动/不可解析 → 显式失败，禁止在无 PR 提交的分支上开工。"""
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
        "sha": "", "ref": "", "reason": "pr_query_failed: timeout"})
    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit.ensure_issue_worktree(RK, "coding", ISSUE, pr_number=PR,
                                       author_pr_head=True)
    assert ("delivery_head_unresolved" in ei.value.reason
            or "pr_query_failed" in ei.value.reason)


def test_coding_issue_worktree_without_pr_stays_on_baseline(src_repo):
    """验收 4：无 PR 的单仓 Issue 工位行为不变，仍基于基线创建。"""
    base_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "coding", ISSUE)
    assert _head(wt) == base_sha
    assert _branch(wt) == f"feat/issue-{ISSUE}"


def test_related_repo_does_not_inherit_main_pr_head(src_repo, monkeypatch):
    """关联仓（strict_delivery=False）不得继承主仓 PR head 去对齐。"""
    base_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    pr_head = _branch_commit(src_repo, "feat/pr", "linked.txt", "linked\n")
    wt = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, delivery_sha=pr_head,
        delivery_ref="feat/pr", strict_delivery=False)
    assert _head(wt) == base_sha


def test_author_realign_archives_unpushed_commits_before_reset(src_repo):
    """Issue #2041 回归：干净但本地领先 PR head 的未推送提交，reset 前必须归档。"""
    pr_head = _branch_commit(src_repo, "feat/pr", "pr.txt", "pr change\n")
    wt = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
        delivery_sha=pr_head, delivery_ref="feat/pr")
    assert _head(wt) == pr_head
    open(os.path.join(wt, "local.txt"), "w", encoding="utf-8").write("local only\n")
    assert _git(["add", "local.txt"], wt).returncode == 0
    assert _git(["commit", "-m", "local unpushed"], wt).returncode == 0
    local_sha = _head(wt)
    assert local_sha != pr_head

    # 再次按原 PR head 对齐 = 非快进 reset，旧本地提交必须先进归档。
    repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
        delivery_sha=pr_head, delivery_ref="feat/pr")
    assert _head(wt) == pr_head, "对齐后 HEAD 应回到 PR head"

    from src.domains.runtime.engine.worktree_guard import reset_archive_root
    bundles = glob.glob(os.path.join(reset_archive_root(RK), "*", "*", "*.bundle"))
    assert bundles, "非快进 reset 前必须生成归档 bundle，不得静默丢弃本地提交"
    preserved = False
    for bundle in bundles:
        r = subprocess.run(["git", "bundle", "list-heads", bundle],
                           capture_output=True, text=True)
        if r.returncode == 0 and local_sha in (r.stdout or ""):
            preserved = True
            break
    assert preserved, f"归档 bundle 未保全被 reset 丢弃的本地提交 {local_sha[:12]}"


def test_author_realign_refuses_reset_when_archive_incomplete(src_repo, monkeypatch):
    """归档不完整时 fail-closed：拒绝 reset，保留现场。"""
    pr_head = _branch_commit(src_repo, "feat/pr", "pr.txt", "pr change\n")
    wt = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
        delivery_sha=pr_head, delivery_ref="feat/pr")
    open(os.path.join(wt, "local.txt"), "w", encoding="utf-8").write("local only\n")
    assert _git(["add", "local.txt"], wt).returncode == 0
    assert _git(["commit", "-m", "local unpushed"], wt).returncode == 0
    local_sha = _head(wt)

    from src.domains.runtime.engine import worktree_guard
    monkeypatch.setattr(
        worktree_guard, "archive_worktree_before_reset",
        lambda *a, **k: {"risk": True, "ok": False, "error": "snapshot incomplete"})

    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit.ensure_issue_worktree(
            RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
            delivery_sha=pr_head, delivery_ref="feat/pr")
    assert "reset_archive_failed" in ei.value.reason
    assert _head(wt) == local_sha, "归档失败必须保留现场，不得 reset"


def test_dispatch_paths_inject_pr_head_for_coding():
    """两条执行路径都要把 GRAPE_REVIEW_HEAD_* 交给 PR 维度 coding 建树。"""
    for src in (inspect.getsource(direct_executor._execute_agent_inner),
                inspect.getsource(agent._execute_task_impl)):
        assert "GRAPE_REVIEW_HEAD_SHA" in src
        assert "GRAPE_REVIEW_HEAD_REF" in src
        assert '_delivery_ctx' in src
        assert 'agent_type == "coding"' in src or '_wt_agent == "coding"' in src
