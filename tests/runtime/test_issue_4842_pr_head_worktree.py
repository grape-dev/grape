"""Issue #4842：QA 会话 worktree 必须落到被审 PR head sha。

背景：QA 注入的 worktree 只挂 PR 分支名，内容停在旧 tip；`scripts/run-checks.sh`
在滞后树上复跑，new finding 全是未触碰文件的伪命中。修复后：

1. 派发侧把 `pull_request.head.sha` / `head.ref` 注入任务 env
   （`GRAPE_REVIEW_HEAD_SHA` / `GRAPE_REVIEW_HEAD_REF`）；
2. inspector（qa）物化 worktree 时以 PR head sha 为检出锚点：本地没有该提交时先
   fetch（sha → head ref → `refs/pull/<n>/head`），再 checkout --detach；
3. 注入后校验 `HEAD == pulls head.sha`，不一致（非只读）显式失败；
4. 只读 gitdir 无法刷新时显式降级，并给出 `git show <sha>:<path>` 替代读取。

跑法：``python3 -m pytest -q tests/runtime/test_issue_4842_pr_head_worktree.py``
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from src.domains.runtime.engine import repogit
from src.domains.runtime.engine import worktree_guard
from src.domains.runtime.pipeline.event_pipeline import _inject_issue_pr_env

RK = "gitcode:owner/repo"
ISSUE = "4842"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _commit(src, name, content):
    (src / name).write_text(content, encoding="utf-8")
    assert _git(["add", name], str(src)).returncode == 0
    r = _git(["commit", "-m", f"add {name}"], str(src))
    assert r.returncode == 0, r.stderr
    return _git(["rev-parse", "HEAD"], str(src)).stdout.strip()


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


# ---------------------------------------------------------------- env 注入


def test_dispatch_env_injects_reviewed_head_sha_and_ref():
    evt = {
        "type": "pull_request_opened",
        "issue_id": f"#{ISSUE}",
        "payload": {"pull_request": {
            "number": 11769,
            "head": {"sha": "a" * 40, "ref": "feat/issue-11769"},
        }},
    }
    env = {}
    _inject_issue_pr_env(env, evt, RK)
    assert env.get("PR_NUMBER") == "11769"
    assert env.get("GRAPE_REVIEW_HEAD_SHA") == "a" * 40
    assert env.get("GRAPE_REVIEW_HEAD_REF") == "feat/issue-11769"


def test_dispatch_env_prefers_explicit_delivery_sha_when_payload_missing_sha():
    evt = {
        "type": "note_hook_pr",
        "issue_id": f"#{ISSUE}",
        "payload": {"pull_request": {"number": 7, "head": {"ref": "hotfix"}}},
    }
    env = {}
    _inject_issue_pr_env(env, evt, RK)
    assert "GRAPE_REVIEW_HEAD_SHA" not in env
    assert env.get("GRAPE_REVIEW_HEAD_REF") == "hotfix"


# ---------------------------------------------------------------- 三分支


def test_inspector_worktree_fetches_and_lands_on_pr_head(src_repo):
    """分支一：复用 worktree 时按新 PR head sha fetch + checkout，HEAD 落在 head.sha。"""
    first = _head(repo_head := repogit.ensure_issue_worktree(
        RK, "qa", ISSUE, delivery_sha=_git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip(),
        delivery_ref="main"))
    assert first == _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()

    new_sha = _commit(src_repo, "b.txt", "v2\n")
    wt = repogit.ensure_issue_worktree(
        RK, "qa", ISSUE, delivery_sha=new_sha, delivery_ref="main")
    assert wt == repo_head
    assert _head(wt) == new_sha
    assert (src_repo.parent / "ws").exists()


def test_inspector_resolves_head_from_pulls_get(src_repo, monkeypatch):
    """派发 payload 只有 pr_number 时，物化层从 pulls get 补取 head sha。"""
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, pr_number="11769",
                                       delivery_sha=init_sha)
    assert _head(wt) == init_sha

    new_sha = _commit(src_repo, "c.txt", "v3\n")
    calls = []

    def _fake_pr_head(repo_key, pr_number, token=""):
        calls.append((repo_key, str(pr_number)))
        return {"sha": new_sha, "ref": "main", "reason": ""}

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake_pr_head)
    wt2 = repogit.ensure_issue_worktree(RK, "qa", ISSUE, pr_number="11769")
    assert wt2 == wt
    assert _head(wt2) == new_sha
    assert calls == [(RK, "11769")]


def test_unrefreshable_head_fails_closed(src_repo):
    """分支二：目标 head sha 无法 fetch（非只读）→ 显式失败，不静默复用旧树。"""
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    bad_sha = "0" * 40
    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit.ensure_issue_worktree(
            RK, "qa", ISSUE, delivery_sha=bad_sha, delivery_ref="no-such-branch")
    assert ei.value.reason == "delivery_head_unrefreshable"
    assert ei.value.expected_baseline == bad_sha


def test_readonly_gitdir_degrades_with_alternative(src_repo, monkeypatch):
    """分支三：只读 gitdir 无法刷新 → 显式降级 + 按 head sha 取文件替代。"""
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    base = repogit.repo_base_dir(RK)
    info: dict = {}
    monkeypatch.setattr(repogit, "ensure_delivery_commit", lambda *a, **k: {
        "ok": False, "readonly": True, "reason": "readonly_gitdir: EROFS",
        "attempts": [], "fetched": ""})
    res = repogit._align_inspector_delivery(
        wt, base, ISSUE, f"feat/issue-{ISSUE}", delivery_info=info, token="",
        delivery_sha="f" * 40, delivery_ref="main", pr_number="", repo_key=RK)
    assert res["aligned"] is False
    assert res["reason"] == "readonly_unrefreshable"
    assert res["head_check"] == "degraded_readonly"
    assert "git show" in res["alternative"]
    assert _head(wt) == init_sha


# ---------------------------------------------------------------- head 校验与替代读取


def test_verify_inspector_head_match_and_mismatch(src_repo):
    wt = repogit.ensure_issue_worktree(
        RK, "qa", ISSUE, delivery_sha=_git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip())
    head = _head(wt)
    ok = worktree_guard.verify_inspector_head(wt, head)
    assert ok["ok"] is True and ok["reason"] == "verified"
    bad = worktree_guard.verify_inspector_head(wt, "1" * 40)
    assert bad["ok"] is False and bad["reason"] == "head_mismatch"


def test_read_file_at_sha_reads_without_touching_worktree(src_repo):
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    assert repogit.read_file_at_sha(wt, init_sha, "a.txt") == "v1\n"
    assert repogit.read_file_at_sha(wt, init_sha, "missing.txt") is None


def test_resolve_pr_head_from_api_extracts_head_sha_and_ref(monkeypatch):
    from src.domains.runtime.vcs import api_client

    class _Client:
        def get_pr(self, n):
            assert n == 11769
            return {"head": {"sha": "b" * 40, "ref": "feat/issue-11769"}}

    monkeypatch.setattr(api_client, "create_client", lambda repo_key, token="": _Client())
    r = repogit.resolve_pr_head_from_api(RK, "11769", token="t")
    assert r == {"sha": "b" * 40, "ref": "feat/issue-11769", "reason": ""}


def test_ensure_worktree_readonly_head_refresh_degrades_not_fails(src_repo, monkeypatch):
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    monkeypatch.setattr(repogit, "ensure_delivery_commit", lambda *a, **k: {
        "ok": False, "readonly": True, "reason": "readonly_gitdir: EROFS",
        "attempts": [], "fetched": ""})
    wt2 = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha="e" * 40)
    assert wt2 == wt
    assert _head(wt2) == init_sha


def test_materialized_platform_files_do_not_block_head_alignment(src_repo):
    """平台物化产物（.skills 等）是未跟踪文件，不得让 head sha 对齐退化为 dirty_skip。"""
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    Path(wt, ".skills").mkdir(parents=True, exist_ok=True)
    Path(wt, ".skills", "x.md").write_text("materialized\n", encoding="utf-8")
    new_sha = _commit(src_repo, "d.txt", "v4\n")
    repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=new_sha, delivery_ref="main")
    assert _head(wt) == new_sha
