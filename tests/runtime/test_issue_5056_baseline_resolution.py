from __future__ import annotations

import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit

REPO = "gitcode:issue5056/test"
ISSUE = "5056"
AGENT = "coding"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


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
        CREDENTIAL_ATTRIBUTION_UNAVAILABLE, TokenResult,
    )

    def _fake(repo_key):
        return TokenResult(token="", repo_key=repo_key,
                           attribution=CREDENTIAL_ATTRIBUTION_UNAVAILABLE,
                           attribution_detail="test: 端口未绑定")

    monkeypatch.setattr(token_resolver, "resolve_exec_token", _fake)
    monkeypatch.setattr(repogit, "repo_base_has_refs", lambda rk: True)


def _src_head(src):
    return _git(["rev-parse", "HEAD"], str(src)).stdout.strip()


def test_master_only_builds_worktree_from_master(tmp_path, monkeypatch):
    src = _init_src(tmp_path, "master_only", "master")
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))

    wt = repogit.ensure_issue_worktree(REPO, AGENT, ISSUE)
    assert wt and os.path.isdir(wt), "master-only 仓库应成功建树"
    assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == "feat/issue-5056"
    assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == _src_head(src), \
        "worktree 必须基于 origin/master 建成"


def test_both_main_and_master_missing_reports_baseline_unavailable(
        tmp_path, monkeypatch, _unavailable_attribution):
    src = _init_src(tmp_path, "develop_only", "develop")
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))

    assert repogit.ensure_issue_worktree(REPO, AGENT, ISSUE) is None

    fail = repogit.worktree_last_failure(REPO, issue_num=ISSUE, agent_type=AGENT)
    assert fail["stage"] == repogit.WORKTREE_STAGE_BASELINE, fail
    assert "无可校验基线" in fail["stderr"]
    assert "main:missing" in fail["stderr"] and "master:missing" in fail["stderr"], fail

    refused = repogit.degrade_refused(REPO, issue_num=ISSUE, agent_type=AGENT)
    assert refused["code"] == repogit.WORKSPACE_BASELINE_UNAVAILABLE, refused

    err = repogit.worktree_failure_error(REPO, issue_num=ISSUE, agent_type=AGENT)
    assert "无可校验基线" in err, err
    assert f"error_code={repogit.WORKSPACE_BASELINE_UNAVAILABLE}" in err, err
    assert repogit.WORKSPACE_WORKTREE_CONFLICT not in err, \
        "基线缺失不得冒充工作区冲突码: %s" % err


def test_requested_candidate_recorded_when_unavailable(
        tmp_path, monkeypatch, _unavailable_attribution):
    src = _init_src(tmp_path, "requested_only", "develop")
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))

    assert repogit.ensure_issue_worktree(
        REPO, AGENT, ISSUE, work_branch="release") is None

    fail = repogit.worktree_last_failure(REPO, issue_num=ISSUE, agent_type=AGENT)
    assert "requested=release" in fail["stderr"], fail
    assert "release:missing" in fail["stderr"], fail


def test_origin_main_behavior_unchanged(tmp_path, monkeypatch):
    src = _init_src(tmp_path, "main_repo", "main")
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))

    wt = repogit.ensure_issue_worktree(REPO, AGENT, ISSUE)
    assert wt and os.path.isdir(wt), "有 origin/main 的仓库行为不得回归"
    assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == _src_head(src)


def test_project_info_falls_back_to_existing_mirror_on_baseline_unavailable(
        tmp_path, monkeypatch):
    from src.domains.runtime.project_info import builder

    src = _init_src(tmp_path, "develop_only_builder", "develop")
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))

    wt = builder._ensure_analysis_worktree(REPO, default_branch="develop")
    assert wt and os.path.isdir(wt), "project-info 分析副本不得因基线语义返回 None 而失效"
    assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == _src_head(src)


def test_ensure_repo_base_multi_falls_back_to_existing_mirror(tmp_path, monkeypatch):
    import json

    src = _init_src(tmp_path, "develop_only_multi", "develop")
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    env = {"GRAPE_LINKED_REPO_TOKENS": json.dumps({REPO: "linked-token"})}

    result = repogit.ensure_repo_base_multi([{"repo_key": REPO}], env=env)
    assert result[REPO] == repogit.repo_base_dir(REPO), result
    assert repogit._is_git_dir(result[REPO]), result


def test_base_branch_resolved_once_per_worktree_build(tmp_path, monkeypatch):
    src = _init_src(tmp_path, "main_once", "main")
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))

    calls = []
    real_resolve = repogit._resolve_base_branch

    def _counted(*args, **kwargs):
        calls.append(args)
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr(repogit, "_resolve_base_branch", _counted)

    wt = repogit.ensure_issue_worktree(REPO, AGENT, ISSUE)
    assert wt
    assert len(calls) == 1, f"单次建树只应解析一次基线，实际 {len(calls)} 次"
