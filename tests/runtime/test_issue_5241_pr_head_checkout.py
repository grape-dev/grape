"""Issue #5241：PR 优化场景（场景 B）预置 worktree 必须检出 PR head。

背景：coding 承接 PR 优化时，服务端预置的工位分支从 `origin/main` 创建
（仅含旧内容），而 PR head 是另一个分支，Agent 直读读不到待修改文件，需手工
checkout。

修复后：
1. 作者类（coding）带 pr_number 时，建树层解析 PR head（delivery_sha/ref 或
   `pulls get`），本地分支名对齐 PR head ref（Issue #6873）并基于 PR head tip 创建；
2. 分支 tracking 指向 `origin/<PR head ref>`，不再指向 `origin/base`；
3. worktree 标记落 `pr_head_available/ref/sha/head_check`，供 Agent Step 0 校验；
4. PR head 无法解析/拉取时**显式告警降级**到基线（marker 记 degraded_unresolved +
   hint），不静默回退 origin/main；
5. 非 PR（issue）工作流（pr_number 为空）基线行为不变。

跑法：``python3 -m pytest -q tests/runtime/test_issue_5241_pr_head_checkout.py``
"""
from __future__ import annotations

import json
import subprocess

import pytest

from src.domains.runtime.engine import repogit

RK = "gitcode:owner/repo"
ISSUE = "5241"
PR = "2"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _commit(src, name, content, branch=None):
    if branch:
        assert _git(["checkout", "-B", branch], str(src)).returncode == 0
    (src / name).write_text(content, encoding="utf-8")
    assert _git(["add", name], str(src)).returncode == 0
    r = _git(["commit", "-m", f"add {name}"], str(src))
    assert r.returncode == 0, r.stderr
    return _git(["rev-parse", "HEAD"], str(src)).stdout.strip()


def _head(wt):
    return repogit.worktree_head_sha(wt)


def _upstream(wt):
    r = _git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"], wt)
    return (r.stdout or "").strip()


def _marker(wt):
    return repogit._read_workspace_marker(wt)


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


def _fake_pr_head(monkeypatch, sha, ref):
    calls = []

    def _fake(repo_key, pr_number, token=""):
        calls.append((repo_key, str(pr_number)))
        return {"sha": sha, "ref": ref, "reason": ""}

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)
    return calls


# ---------------------------------------------------------------- PR head 检出


def test_coding_pr_worktree_checked_out_at_pr_head(src_repo, monkeypatch):
    """分支一：coding + pr_number → 工位 HEAD == PR head sha，可直读 PR 变更文件。"""
    pr_sha = _commit(src_repo, "pr.txt", "pr-change\n", branch="feat/issue-5241")
    calls = _fake_pr_head(monkeypatch, pr_sha, "feat/issue-5241")

    wt = repogit.ensure_issue_worktree(RK, "coding", ISSUE, pr_number=PR)

    assert wt, "PR 优化场景应成功预置工位"
    assert _head(wt) == pr_sha
    assert (src_repo.parent / "ws").exists()
    with open(f"{wt}/pr.txt", encoding="utf-8") as f:
        assert f.read() == "pr-change\n", "Agent 直读即可拿到 PR 变更内容"
    assert calls == [(RK, PR)]


def test_coding_pr_branch_tracks_pr_head_ref(src_repo, monkeypatch):
    """分支二：本地分支名对齐 PR head ref（Issue #6873），并 tracking PR head。"""
    pr_sha = _commit(src_repo, "pr.txt", "pr-change\n", branch="feat/issue-5241")
    _fake_pr_head(monkeypatch, pr_sha, "feat/issue-5241")

    wt = repogit.ensure_issue_worktree(RK, "coding", ISSUE, pr_number=PR)

    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip()
    assert branch == "feat/issue-5241", \
        "Issue #6873：PR 优化工位分支名必须等于 PR head ref"
    assert _upstream(wt) == "origin/feat/issue-5241", \
        "tracking 必须指向 PR head，而不是 origin/main"
    assert _git(["merge-base", "--is-ancestor", pr_sha, "HEAD"], wt).returncode == 0


def test_coding_pr_marker_records_pr_head_metadata(src_repo, monkeypatch):
    """分支三：worktree 标记落 PR head ref/sha 与核验结论，供 Step 0 校验。"""
    pr_sha = _commit(src_repo, "pr.txt", "pr-change\n", branch="feat/issue-5241")
    _fake_pr_head(monkeypatch, pr_sha, "feat/issue-5241")

    wt = repogit.ensure_issue_worktree(RK, "coding", ISSUE, pr_number=PR)

    m = _marker(wt)
    assert m.get("pr_head_ref") == "feat/issue-5241"
    assert m.get("pr_head_sha") == pr_sha
    assert m.get("pr_head_available") is True
    assert m.get("pr_head_head_check") == "verified"
    assert not m.get("pr_head_hint")

    view = repogit.read_workspace_pr_head(wt)
    assert view["available"] is True
    assert view["sha"] == pr_sha and view["ref"] == "feat/issue-5241"


def test_coding_pr_reuse_realigns_to_new_pr_head(src_repo, monkeypatch):
    """分支四：复用工位时按最新 PR head sha 对齐（force-push/新增提交后）。"""
    first_sha = _commit(src_repo, "pr1.txt", "v1\n", branch="feat/issue-5241")
    _fake_pr_head(monkeypatch, first_sha, "feat/issue-5241")
    wt = repogit.ensure_issue_worktree(RK, "coding", ISSUE, pr_number=PR)
    assert _head(wt) == first_sha

    second_sha = _commit(src_repo, "pr2.txt", "v2\n", branch="feat/issue-5241")
    _fake_pr_head(monkeypatch, second_sha, "feat/issue-5241")
    wt2 = repogit.ensure_issue_worktree(RK, "coding", ISSUE, pr_number=PR)

    assert wt2 == wt
    assert _head(wt2) == second_sha, "复用必须对齐到最新 PR head，而不是停在旧 tip"
    with open(f"{wt2}/pr2.txt", encoding="utf-8") as f:
        assert f.read() == "v2\n"
    assert _marker(wt2).get("pr_head_head_check") == "verified"


# ---------------------------------------------------------------- 显式降级


def test_coding_pr_head_unresolved_degrades_with_warning(src_repo, monkeypatch):
    """分支五：PR head 无法解析 → 显式降级到基线，不静默回退；marker 记降级与提示。"""
    base_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()

    def _fake(repo_key, pr_number, token=""):
        return {"sha": "", "ref": "", "reason": "pr_query_failed: timeout"}

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    wt = repogit.ensure_issue_worktree(RK, "coding", ISSUE, pr_number=PR)

    assert wt, "PR head 缺失应降级建树而非整任务失败"
    assert _head(wt) == base_sha, "降级后检出基线"
    m = _marker(wt)
    assert m.get("pr_head_available") is False
    assert m.get("pr_head_head_check") == "degraded_unresolved"
    assert "PR head" in (m.get("pr_head_hint") or "")


def test_coding_pr_head_unfetchable_degrades_with_warning(src_repo, monkeypatch):
    """分支五补：PR head sha 解析到但无法 fetch → 显式降级（不静默用基线冒充）。"""
    base_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    bad_sha = "0" * 40
    _fake_pr_head(monkeypatch, bad_sha, "no-such-branch")

    wt = repogit.ensure_issue_worktree(RK, "coding", ISSUE, pr_number=PR)

    assert wt
    assert _head(wt) == base_sha
    m = _marker(wt)
    assert m.get("pr_head_available") is False
    assert m.get("pr_head_head_check") == "degraded_unresolved"


# ---------------------------------------------------------------- 非 PR 回归


def test_issue_workflow_without_pr_is_unchanged(src_repo, monkeypatch):
    """分支六：非 PR（issue）工作流不启用 PR head 检出，基线行为不变。"""
    base_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    called = []
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda *a, **k: called.append(1) or {"sha": "", "ref": "", "reason": ""})

    wt = repogit.ensure_issue_worktree(RK, "coding", ISSUE)

    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip()
    assert branch == f"feat/issue-{ISSUE}"
    assert _head(wt) == base_sha
    assert _upstream(wt) == "origin/main"
    m = _marker(wt)
    assert "pr_head_available" not in m
    assert "pr_head_sha" not in m
    assert not called, "非 PR 工作流不得解析 PR head"