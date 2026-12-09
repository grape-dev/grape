"""Issue #5286：QA worktree 本地基线 ref 过期导致基线对比偏差。

复现场景：QA 工作区 HEAD 已对齐被审 PR head（基于**新**基线，已含已合入产物），
但共享 bare mirror 的本地基线 ref（`refs/heads/<base>`）仍停在旧提交。此时
`git diff <base>...HEAD` 会把已合入产物误计入本次 PR 变更（33 files 而非 30）。

修复后：inspector 建树/复用检出 PR head 后刷新 `origin/<base>` 与本地 `<base>` ref
（仅刷新 ref，不移动 HEAD、不做 ff），基线 diff 不再包含已合入产物。

跑法：``python3 -m pytest -q tests/runtime/test_issue_5286_inspector_baseline_refresh.py``
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from src.domains.runtime.engine import repogit

REPO = "gitcode:owner/repo"
ISSUE = "5286"
RUN_FILE = "run/RUN-20261201-002/artifact.txt"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _commit_file(repo, rel, content, msg):
    p = Path(repo) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    assert _git(["add", rel], str(repo)).returncode == 0
    r = _git(["commit", "-m", msg], str(repo))
    assert r.returncode == 0, r.stderr
    return _git(["rev-parse", "HEAD"], str(repo)).stdout.strip()


@pytest.fixture
def git_src(tmp_path):
    """本地源仓库：main 基线（一个 commit）。"""
    src = tmp_path / "src"
    src.mkdir()
    assert _git(["init", "-b", "main"], str(src)).returncode == 0
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    assert _git(["commit", "-m", "init"], str(src)).returncode == 0
    return src


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    repogit.clear_worktree_failure()
    yield
    repogit.clear_worktree_failure()


def _wt(agent="coding", **kw):
    wt = repogit.ensure_issue_worktree(REPO, agent, ISSUE, **kw)
    assert wt, "ensure_issue_worktree 应成功预置 worktree"
    return wt


def _changed(wt, base):
    out = _git(["diff", "--name-only", f"{base}...HEAD"], wt).stdout
    return [x for x in out.splitlines() if x.strip()]


def test_inspector_refreshes_local_baseline_after_pr_head_checkout(git_src):
    """复现「本地基线过期」→ inspector 建树后本地基线追上 origin，基线 diff 不含已合入产物。"""
    coding_wt = _wt(agent="coding")
    old_main = _git(["rev-parse", "refs/heads/main"], coding_wt).stdout.strip()

    # 基线前进：已合入的 run 产物进入 origin/main（本地基线 ref 不会随 fetch 自动前进）
    new_main = _commit_file(git_src, RUN_FILE, "merged artifact", "merge run artifact")
    assert _git(["fetch", "origin", "main"], coding_wt).returncode == 0
    # PR 分支基于「新基线」：HEAD 已含 run 产物
    assert _git(["reset", "--hard", "origin/main"], coding_wt).returncode == 0
    pr_sha = _commit_file(coding_wt, "src/feature.py", "print('ok')", "feat: add feature")
    assert _git(["push", "origin",
                 "HEAD:refs/heads/feat/issue-5286"], coding_wt).returncode == 0

    # 建树前：共享 bare mirror 本地 main 仍停在旧提交（复现根因）
    assert _git(["rev-parse", "refs/heads/main"], coding_wt).stdout.strip() == old_main
    assert old_main != new_main

    qa_wt = _wt(agent="qa", delivery_branch="feat/issue-5286", delivery_info={})

    # HEAD 保持交付 sha（只刷新 ref，不移动 HEAD）
    assert _git(["rev-parse", "HEAD"], qa_wt).stdout.strip() == pr_sha
    # 本地基线已追上 origin（Issue #5286 核心修复）
    local_main = _git(["rev-parse", "refs/heads/main"], qa_wt).stdout.strip()
    origin_main = _git(["rev-parse", "origin/main"], qa_wt).stdout.strip()
    assert local_main == new_main == origin_main, "inspector 建树后本地基线应追上 origin"

    # 用修复后的基线 diff：不含已合入 run 产物，只剩本次 PR 改动
    refreshed = _changed(qa_wt, "origin/main")
    assert refreshed == ["src/feature.py"], refreshed

    # 对照：用过期旧基线会误把 run 产物计入（证明回归确实覆盖复现场景）
    stale = _changed(qa_wt, old_main)
    assert RUN_FILE in stale, "过期本地基线本应把已合入产物误计入"


def test_refresh_baseline_ref_does_not_move_head(git_src):
    """`_refresh_baseline_ref` 只更新 ref，HEAD/detached 指向不变。"""
    coding_wt = _wt(agent="coding")
    old_main = _git(["rev-parse", "refs/heads/main"], coding_wt).stdout.strip()
    head_before = _git(["rev-parse", "HEAD"], coding_wt).stdout.strip()

    new_main = _commit_file(git_src, RUN_FILE, "merged artifact", "merge run artifact")
    origin_sha, local_updated = repogit._refresh_baseline_ref(coding_wt, "main")

    assert origin_sha == new_main
    assert local_updated is True
    assert _git(["rev-parse", "HEAD"], coding_wt).stdout.strip() == head_before
    assert _git(["rev-parse", "refs/heads/main"], coding_wt).stdout.strip() == new_main
    assert old_main != new_main


def test_reused_inspector_worktree_refreshes_baseline(git_src):
    """复用已有 inspector 工作区时同样刷新本地基线 ref（初始化/复用共用刷新路径）。"""
    coding_wt = _wt(agent="coding")
    assert _git(["push", "origin",
                 "HEAD:refs/heads/feat/issue-5286"], coding_wt).returncode == 0

    qa_wt = _wt(agent="qa", delivery_branch="feat/issue-5286", delivery_info={})
    assert qa_wt

    # 复用前基线再次前进（本地 ref 不会随 fetch 自动前进）
    new_main = _commit_file(git_src, "run/RUN-20261202-003/artifact.txt",
                            "merged second artifact", "merge second artifact")
    assert _git(["fetch", "origin", "main"], qa_wt).returncode == 0
    assert _git(["rev-parse", "refs/heads/main"], qa_wt).stdout.strip() != new_main

    reused = _wt(agent="qa", delivery_branch="feat/issue-5286", delivery_info={})
    assert reused == qa_wt, "同一 issue/agent 应复用既有工作区"
    local_main = _git(["rev-parse", "refs/heads/main"], qa_wt).stdout.strip()
    origin_main = _git(["rev-parse", "origin/main"], qa_wt).stdout.strip()
    assert local_main == new_main == origin_main, "复用后本地基线应追上 origin"


def test_refresh_baseline_ref_preserves_unpushed_local_tip(git_src):
    """本地基线存在 origin 未包含的提交时，改写前先落 refs/grape-preserved/。"""
    coding_wt = _wt(agent="coding")
    old_main = _git(["rev-parse", "refs/heads/main"], coding_wt).stdout.strip()
    tree = _git(["rev-parse", "refs/heads/main^{tree}"], coding_wt).stdout.strip()
    local_sha = _git(["commit-tree", tree, "-p", old_main, "-m",
                      "local only commit"], coding_wt).stdout.strip()
    assert local_sha
    assert _git(["update-ref", "refs/heads/main", local_sha],
                coding_wt).returncode == 0

    _commit_file(git_src, RUN_FILE, "merged artifact", "merge run artifact")
    origin_sha, local_updated = repogit._refresh_baseline_ref(coding_wt, "main")

    assert origin_sha and origin_sha != local_sha
    assert local_updated is True
    preserved = _git(["rev-parse", "--verify", "--quiet",
                      f"refs/grape-preserved/baseline-main-{local_sha[:12]}"],
                     coding_wt).stdout.strip()
    assert preserved == local_sha, "改写前应保留未被远端包含的本地 tip"


def test_inspector_baseline_gate_still_skipped(git_src, caplog):
    """刷新基线 ref 不改变 inspector 不进入分支基线闸门的语义（交付提交 ahead 不失败）。"""
    coding_wt = _wt(agent="coding")
    _commit_file(coding_wt, "src/feature.py", "print('ok')", "feat: add feature")
    assert _git(["push", "origin",
                 "HEAD:refs/heads/feat/issue-5286"], coding_wt).returncode == 0

    qa_wt = _wt(agent="qa", delivery_branch="feat/issue-5286", delivery_info={})
    assert qa_wt
    msgs = [r.getMessage() for r in caplog.records]
    assert any("workspace baseline gate skipped for inspector" in m for m in msgs)