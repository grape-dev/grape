"""Issue #5180：工作区基线按仓库默认分支解析（不再硬编码 origin/main）。

覆盖三条验收：
1. 默认分支非 main（origin/HEAD 缺失）时经 VCS default_branch 兜底成功建树；
2. origin/HEAD 的 symbolic-ref 优先于 VCS default_branch；
3. 全部候选不可校验时，失败面携带仓库默认候选与镜像可见分支清单。
"""
from __future__ import annotations

import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit

REPO = "gitcode:issue5180/test"
ISSUE = "5180"
AGENT = "coding"
DEFAULT_BRANCH = "Super-Delivery-Person"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, check=False,
                          capture_output=True, text=True)


def _init_src(tmp_path, name, branch, extra=()):
    src = tmp_path / name
    src.mkdir()
    _git(["init", "-b", branch], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    for b in extra:
        _git(["branch", b], str(src))
    return src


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


def test_non_main_default_resolved_via_vcs_fallback(tmp_path, monkeypatch):
    src = _init_src(tmp_path, "non_main", DEFAULT_BRANCH)
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    monkeypatch.setattr(repogit, "_fetch_remote_default_branch",
                        lambda repo_key, token="": DEFAULT_BRANCH)

    wt = repogit.ensure_issue_worktree(REPO, AGENT, ISSUE)

    assert wt and os.path.isdir(wt), "非 main 默认分支仓库应成功建树"
    assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == \
        f"feat/issue-{ISSUE}"
    assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == \
        _git(["rev-parse", "HEAD"], str(src)).stdout.strip()


def test_origin_head_preferred_over_vcs_default(tmp_path, monkeypatch):
    src = _init_src(tmp_path, "origin_head", "release-x", extra=("vcs-branch",))
    bare = tmp_path / "bare.git"
    bare.mkdir()
    _git(["init", "--bare"], str(bare))
    for branch in ("release-x", "vcs-branch"):
        _git(["push", str(bare), f"refs/heads/{branch}:refs/remotes/origin/{branch}"],
             str(src))
    _git(["symbolic-ref", "refs/remotes/origin/HEAD",
          "refs/remotes/origin/release-x"], str(bare))
    monkeypatch.setattr(repogit, "_local_repo_branch_names",
                        lambda repo_key: (None, ""))
    monkeypatch.setattr(repogit, "_fetch_remote_default_branch",
                        lambda repo_key, token="": "vcs-branch")

    resolved = repogit._default_base_branch(
        str(bare), repo_key="gitcode:issue5180/origin-head")

    assert resolved == "release-x", "origin/HEAD 必须优先于 VCS default_branch"


def test_all_candidates_fail_exposes_repo_defaults_and_available_branches(
        tmp_path, monkeypatch, _unavailable_attribution):
    src = _init_src(tmp_path, "develop_only", "develop")
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    monkeypatch.setattr(repogit, "_fetch_remote_default_branch",
                        lambda repo_key, token="": "ghost")

    assert repogit.ensure_issue_worktree(REPO, AGENT, ISSUE) is None

    fail = repogit.worktree_last_failure(REPO, issue_num=ISSUE, agent_type=AGENT)
    assert fail["stage"] == repogit.WORKTREE_STAGE_BASELINE, fail
    text = fail["stderr"]
    assert "ghost:missing" in text, text
    assert "main:missing" in text and "master:missing" in text, text
    assert "available=develop" in text, text
    refused = repogit.degrade_refused(REPO, issue_num=ISSUE, agent_type=AGENT)
    assert refused["code"] == repogit.WORKSPACE_BASELINE_UNAVAILABLE, refused