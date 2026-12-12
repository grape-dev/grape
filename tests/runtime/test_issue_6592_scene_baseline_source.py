"""Issue #6592：场景基线 ≠ 仓库默认分支时，工作区 expected_baseline 取场景基线。

覆盖：
1. 注入场景基线（work_branch）时 worktree 基于该基线建成，不是仓库默认分支；
2. env 未注入时按 Issue 绑定场景回退读取，同样取场景基线而非默认分支；
3. 解析出的基线来源显式记录（scene_injected / repo_default），失败文本可读来源。
"""
from __future__ import annotations

import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit
from src.kernel.baseline_naming import (
    REPO_DEFAULT_SOURCE,
    SCENE_INJECTED_SOURCE,
)

REPO = "gitcode:issue6592/test"
ISSUE = "6592"
AGENT = "coding"
DEFAULT_BRANCH = "main"
SCENE_BRANCH = "weekly-11-zhn"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, check=False,
                          capture_output=True, text=True)


def _init_src(tmp_path):
    """默认分支 main 与场景基线各有不同 tip，确保能区分检出源。"""
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", DEFAULT_BRANCH], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("base", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "base"], str(src))
    _git(["checkout", "-b", SCENE_BRANCH], str(src))
    (src / "scene.txt").write_text("scene", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "scene"], str(src))
    _git(["checkout", DEFAULT_BRANCH], str(src))
    return src


def _head(src):
    return _git(["rev-parse", "HEAD"], str(src)).stdout.strip()


def _branch_head(src, branch):
    return _git(["rev-parse", f"refs/heads/{branch}"], str(src)).stdout.strip()


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    repogit.clear_worktree_failure()
    yield
    repogit.clear_worktree_failure()


@pytest.fixture
def _unavailable_attribution(monkeypatch):
    from src.kernel import token_resolver
    from src.kernel.token_resolver import (
        CREDENTIAL_ATTRIBUTION_UNAVAILABLE,
        TokenResult,
    )

    def _fake(repo_key):
        return TokenResult(token="", repo_key=repo_key,
                           attribution=CREDENTIAL_ATTRIBUTION_UNAVAILABLE,
                           attribution_detail="test: 端口未绑定")

    monkeypatch.setattr(token_resolver, "resolve_exec_token", _fake)
    monkeypatch.setattr(repogit, "repo_base_has_refs", lambda rk: True)


def test_injected_scene_baseline_builds_worktree_and_records_source(tmp_path, monkeypatch):
    src = _init_src(tmp_path)
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))

    wt = repogit.ensure_issue_worktree(REPO, AGENT, ISSUE, work_branch=SCENE_BRANCH)

    assert wt and os.path.isdir(wt)
    assert _head(wt) == _branch_head(src, SCENE_BRANCH)
    assert _head(wt) != _branch_head(src, DEFAULT_BRANCH)
    marker = repogit._read_workspace_marker(wt)
    assert marker["baseline"] == SCENE_BRANCH
    assert marker["baseline_source"] == SCENE_INJECTED_SOURCE


def test_scene_baseline_fallback_reads_issue_bound_scene(tmp_path, monkeypatch):
    """env 未注入时按 Issue 绑定场景读取，不得回落默认分支。"""
    src = _init_src(tmp_path)
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    seen = {}

    def _scene(repo_key, issue_id="", *, scene_id=""):
        seen["args"] = (repo_key, issue_id)
        return SCENE_BRANCH

    monkeypatch.setattr(repogit, "_read_scene_work_branch", _scene)

    wt = repogit.ensure_issue_worktree(REPO, AGENT, ISSUE)

    assert wt
    assert seen["args"] == (REPO, ISSUE)
    assert _head(wt) == _branch_head(src, SCENE_BRANCH)
    marker = repogit._read_workspace_marker(wt)
    assert marker["baseline_source"] == SCENE_INJECTED_SOURCE


def test_missing_scene_baseline_falls_back_and_records_default_source(
        tmp_path, monkeypatch, _unavailable_attribution):
    src = _init_src(tmp_path)
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))

    wt = repogit.ensure_issue_worktree(
        REPO, AGENT, ISSUE, work_branch="absent-scene-branch")

    assert wt
    assert _head(wt) == _branch_head(src, DEFAULT_BRANCH)
    marker = repogit._read_workspace_marker(wt)
    assert marker["baseline"] == DEFAULT_BRANCH
    assert marker["baseline_source"] == REPO_DEFAULT_SOURCE


def test_failure_text_exposes_baseline_source():
    err = repogit.WorkspaceBaselineError(
        ISSUE, "/tmp/wt", SCENE_BRANCH, "feat/issue-6592@abc123",
        118, 18, "diverged_unaligned", requested_baseline=DEFAULT_BRANCH,
        expected_baseline_source=SCENE_INJECTED_SOURCE)

    assert f"expected_baseline_source={SCENE_INJECTED_SOURCE}" in str(err)
    assert err.to_dict()["expected_baseline_source"] == SCENE_INJECTED_SOURCE
    assert repogit.parse_baseline_error_text(str(err)) == err.to_dict()
    assert err.format_one_line() == str(err)