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
    base_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    pr_head = _branch_commit(src_repo, "feat/pr", "pr.txt", "pr change\n")
    wt = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
        delivery_sha=pr_head, delivery_ref="feat/pr")
    assert wt
    assert _head(wt) == pr_head
    assert _branch(wt) == "feat/pr"
    assert _git(["merge-base", "--is-ancestor", base_sha, pr_head],
                str(src_repo)).returncode == 0


def test_coding_pr_worktree_resolves_head_from_pulls_get(src_repo, monkeypatch):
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
    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit.ensure_issue_worktree(
            RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
            delivery_sha="0" * 40, delivery_ref="no-such-branch")
    assert ei.value.reason == "delivery_head_unrefreshable"


def test_coding_pr_unresolved_head_fails_closed(src_repo, monkeypatch):
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
        "sha": "", "ref": "", "reason": "pr_query_failed: timeout"})
    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit.ensure_issue_worktree(RK, "coding", ISSUE, pr_number=PR,
                                       author_pr_head=True)
    assert ("delivery_head_unresolved" in ei.value.reason
            or "pr_query_failed" in ei.value.reason)


def test_coding_issue_worktree_without_pr_stays_on_baseline(src_repo):
    base_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "coding", ISSUE)
    assert _head(wt) == base_sha
    assert _branch(wt) == f"feat/issue-{ISSUE}"


def test_related_repo_does_not_inherit_main_pr_head(src_repo, monkeypatch):
    base_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    pr_head = _branch_commit(src_repo, "feat/pr", "linked.txt", "linked\n")
    wt = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, delivery_sha=pr_head,
        delivery_ref="feat/pr", strict_delivery=False)
    assert _head(wt) == base_sha
    assert _branch(wt) == f"feat/issue-{ISSUE}-pr-{PR}"


def test_author_realign_archives_unpushed_commits_before_reset(src_repo):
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
    for src in (inspect.getsource(direct_executor._execute_agent_inner),
                inspect.getsource(agent._execute_task_impl)):
        assert "GRAPE_REVIEW_HEAD_SHA" in src
        assert "GRAPE_REVIEW_HEAD_REF" in src
        assert '_delivery_ctx' in src
        assert 'agent_type == "coding"' in src or '_wt_agent == "coding"' in src


def test_issue6873_direct_push_updates_pr_head_without_stray_branch(src_repo):
    head_ref = f"feat/issue-{ISSUE}"
    pr_head = _branch_commit(src_repo, head_ref, "pr.txt", "pr change\n")
    wt = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
        delivery_sha=pr_head, delivery_ref=head_ref)
    assert wt
    assert _branch(wt) == head_ref, "本地分支名必须等于 PR head ref"

    with open(os.path.join(wt, "fix.txt"), "w", encoding="utf-8") as f:
        f.write("fix\n")
    assert _git(["add", "fix.txt"], wt).returncode == 0
    assert _git(["commit", "-m", "fix"], wt).returncode == 0
    new_sha = _git(["rev-parse", "HEAD"], wt).stdout.strip()

    r = _git(["push", "origin", head_ref], wt)
    assert r.returncode == 0, r.stderr
    tip = _git(["rev-parse", "--verify", head_ref], str(src_repo)).stdout.strip()
    assert tip == new_sha, "直接 push 后 PR head 必须前进"

    branches = _git(["branch", "--list"], str(src_repo)).stdout
    assert f"{head_ref}-pr-{PR}" not in branches, \
        "不得出现 -pr-N 游离分支"


def test_issue6873_terminal_cleanup_uses_real_pr_head_branch(src_repo, monkeypatch):
    from src.domains.runtime.engine import cleanup
    from src.kernel.repo_key import workspace_repo_dir

    monkeypatch.setattr(repogit, "_active_workspace_sessions", lambda: set())
    monkeypatch.setattr(cleanup, "_active_issue_sibling_tasks", lambda *a, **k: set())
    head_ref = f"feat/issue-{ISSUE}"
    pr_head = _branch_commit(src_repo, head_ref, "pr.txt", "pr change\n")

    wt = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
        delivery_sha=pr_head, delivery_ref=head_ref)
    assert wt and _branch(wt) == head_ref
    assert _git(["commit", "--allow-empty", "-m", "pushed work"], wt).returncode == 0
    pushed_head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    assert _git(["push", "origin", head_ref], wt).returncode == 0

    assert repogit.remove_issue_worktree_if_pushed(
        RK, "coding", ISSUE, pr_number=PR) is True
    assert not os.path.isdir(wt)

    artifacts = os.path.join(workspace_repo_dir(RK), "artifacts")
    un_arch = os.path.join(artifacts, f"workspace-issue{ISSUE}-coding-unpushed.patch")
    assert not os.path.exists(un_arch), \
        "已推送提交不得被误判为未推送而归档"

    wt2 = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
        delivery_sha=pushed_head, delivery_ref=head_ref)
    assert wt2 and _branch(wt2) == head_ref
    assert _git(["commit", "--allow-empty", "-m", "unpushed work"], wt2).returncode == 0

    assert repogit.remove_issue_worktree_if_pushed(
        RK, "coding", ISSUE, pr_number=PR) is True
    assert not os.path.isdir(wt2)
    assert os.path.isfile(un_arch), "未推送提交必须落 -unpushed 归档后再移除"


def test_issue6873_dispatch_card_carries_pr_head_ref():
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {
        "type": "pull_request_updated",
        "repository": "owner/repo",
        "repo_key": RK,
        "issue_id": f"#{ISSUE}",
        "payload": {"pull_request": {"number": int(PR)},
                    "pr_head_ref": f"feat/issue-{ISSUE}"},
    }
    prompt = build_devops_agent_prompt(evt, [], "", [], agent_type="coding")
    assert "PR head 分支（派发卡片一致性锚点" in prompt
    assert f"feat/issue-{ISSUE}" in prompt
    assert "HEAD:<ref>" in prompt
    assert "关联仓" in prompt and "禁止把该 ref 推到关联仓" in prompt
    assert "关联仓 worktree 当前实际分支" in prompt
    assert "git branch --show-current" in prompt
    assert "按各自 `feat/issue-{N}` 分支推送" not in prompt


def test_issue6873_apply_injects_and_refreshes_pr_head_env(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    head_sha = "a" * 40
    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: {"sha": head_sha, "ref": "feat/live", "reason": "",
                         "base_sha": "b" * 40, "base_ref": "weekly-mys"})
    evt = {
        "type": "a2a_event",
        "payload": {"pr_number": str(PR), "context": "review PR head"},
        "_env_extra": {},
    }
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, evt["payload"])
    assert fields["delivery_ref"] == "feat/live"
    assert fields["pr_head_ref"] == "feat/live"
    assert evt["payload"]["pr_head_ref"] == "feat/live"
    assert evt["_env_extra"]["GRAPE_PR_HEAD_REF"] == "feat/live"
    assert evt["_env_extra"]["GRAPE_REVIEW_HEAD_REF"] == "feat/live"

    stale_evt = {
        "type": "a2a_event",
        "payload": {"pr_number": str(PR), "context": "review PR head"},
        "_env_extra": {"GRAPE_PR_HEAD_REF": "feat/old",
                       "GRAPE_REVIEW_HEAD_REF": "feat/old"},
    }
    apply_a2a_sha_authority(RK, 0, "coding", stale_evt, stale_evt["payload"])
    assert stale_evt["_env_extra"]["GRAPE_PR_HEAD_REF"] == "feat/live", \
        "事件已带旧值时，权威 delivery_ref 刷新后 GRAPE_PR_HEAD_REF 不得残留旧 ref"
    assert stale_evt["_env_extra"]["GRAPE_REVIEW_HEAD_REF"] == "feat/live"


def test_issue6873_sha_authority_payload_and_echo_carry_pr_head_ref():
    from src.domains.runtime.engine.a2a_sha_authority import (
        build_event_sha_echo, build_sha_authority_payload)

    fields = build_sha_authority_payload(
        "review", PR, RK, "coding", capture_base=True,
        resolver=lambda repo_key, pr: {
            "sha": "c" * 40, "ref": "feat/pr",
            "base_sha": "d" * 40, "base_ref": "weekly-mys"})
    assert fields["delivery_ref"] == "feat/pr"
    assert fields["pr_head_ref"] == "feat/pr"

    echo = build_event_sha_echo(fields)
    assert echo and echo["delivery_ref"] == "feat/pr"
    assert echo["pr_head_ref"] == "feat/pr"


def test_issue6873_prefixed_pr_head_ref_tracks_normalized_branch(src_repo):
    head_ref = "feat/prefixed"
    pr_head = _branch_commit(src_repo, head_ref, "pr.txt", "pr change\n")
    wt = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
        delivery_sha=pr_head, delivery_ref=f"refs/heads/{head_ref}")
    assert wt
    assert _branch(wt) == head_ref
    upstream = _git(
        ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], wt)
    assert upstream.returncode == 0, upstream.stderr
    assert upstream.stdout.strip() == f"origin/{head_ref}"
    assert repogit.read_workspace_pr_head(wt)["ref"] == head_ref


def test_issue6873_terminal_cleanup_detached_prefers_marker_pr_head_ref(
        src_repo, monkeypatch):
    from src.domains.runtime.engine import cleanup
    from src.kernel.repo_key import workspace_repo_dir

    monkeypatch.setattr(repogit, "_active_workspace_sessions", lambda: set())
    monkeypatch.setattr(cleanup, "_active_issue_sibling_tasks", lambda *a, **k: set())
    head_ref = f"feat/issue-{ISSUE}"
    pr_head = _branch_commit(src_repo, head_ref, "pr.txt", "pr change\n")
    wt = repogit.ensure_issue_worktree(
        RK, "coding", ISSUE, pr_number=PR, author_pr_head=True,
        delivery_sha=pr_head, delivery_ref=head_ref)
    assert wt and _branch(wt) == head_ref
    assert _git(["push", "origin", head_ref], wt).returncode == 0
    assert _git(["checkout", "--detach", "HEAD"], wt).returncode == 0
    assert _branch(wt) == "HEAD"

    assert repogit.remove_issue_worktree_if_pushed(
        RK, "coding", ISSUE, pr_number=PR) is True
    assert not os.path.isdir(wt)
    artifacts = os.path.join(workspace_repo_dir(RK), "artifacts")
    un_arch = os.path.join(artifacts, f"workspace-issue{ISSUE}-coding-unpushed.patch")
    assert not os.path.exists(un_arch), \
        "detached 工位已推送提交不得按派生分支误判为未推送而归档"
