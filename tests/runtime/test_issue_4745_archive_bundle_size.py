"""Issue #4745：归档 bundle 只承载远端不可达提交，archive 受单仓总量水位约束。

覆盖：
- 干净基线工作区（仅未跟踪改动触发归档）不产 bundle，dirty/untracked 仍保全；
- 有未推送提交时 bundle 含该 HEAD，可被 verify/fetch 恢复；
- 归档完成后按 archive 总量水位淘汰最老快照，每个 issue 最新一份不被删。
"""
import os
import subprocess
from types import SimpleNamespace

import pytest

from src.domains.runtime.engine import repogit
from src.domains.runtime.engine import worktree_guard as wg


def _git(args, cwd, check=False):
    r = subprocess.run(["git", "-C", cwd] + args, check=False,
                       capture_output=True, text=True)
    if check:
        assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r


@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src), check=True)
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(["add", "-A"], str(src), check=True)
    _git(["commit", "-m", "init"], str(src), check=True)
    return src


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    return str(tmp_path / "ws")


@pytest.fixture
def repo(git_src, ws, monkeypatch):
    rk = "gitcode:owner/repo"
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    return rk


def _wt(rk, num, agent="coding"):
    wt = repogit.ensure_issue_worktree(rk, agent, num)
    assert wt and os.path.isdir(wt)
    _git(["config", "user.email", "test@example.com"], wt)
    _git(["config", "user.name", "Test User"], wt)
    return wt


def test_clean_worktree_archives_without_full_history_bundle(repo):
    """无未推送提交：不产等于仓库历史体积的 bundle，未跟踪内容仍进快照。"""
    wt = _wt(repo, "4745a")
    with open(os.path.join(wt, "new.py"), "w", encoding="utf-8") as f:
        f.write("impl\n")

    res = wg.archive_worktree_before_reset(wt, repo, "4745a", "coding",
                                           reason="task_terminal")
    assert res["ok"] is True and res["archived"] is True, res
    assert res.get("bundle_created") is False, res
    assert res.get("bundle_skipped") == "no_unpushed_commits", res
    assert not os.path.isfile(res["bundle_path"]), "空范围不得产 bundle"

    rec = wg.load_reset_record(repo, "4745a", "coding")
    assert rec["bundle_created"] is False
    assert "new.py" in rec["untracked_snapshot"]
    assert repogit.latest_archived_bundle(repo, "4745a", "coding") == ""


def test_skipped_bundle_not_advertised_to_next_round(repo):
    """未产 bundle 时，下一轮注入既不宣告 bundle，也不给 fetch 指引。"""
    wt = _wt(repo, "4745d")
    with open(os.path.join(wt, "new.py"), "w", encoding="utf-8") as f:
        f.write("impl\n")
    res = wg.archive_worktree_before_reset(wt, repo, "4745d", "coding",
                                           reason="task_terminal")
    assert res["ok"] is True and res["bundle_created"] is False, res

    env = {}
    prompt, injected = wg.inject_reset_context(
        {"repo_key": repo, "agent_type": "coding", "issue_id": "#4745d",
         "task_id": "t_4745d"}, env, "BASE")
    assert injected is True
    assert "git fetch <bundle_path>" not in prompt, prompt
    assert "worktree.bundle" not in prompt, prompt
    assert env["GRAPE_WORKTREE_RESET_INFO"]
    assert '"bundle_created": false' in env["GRAPE_WORKTREE_RESET_INFO"]


def test_unpushed_commit_bundle_preserves_head(repo):
    """有未推送提交：bundle 含该 HEAD，且 prerequisite 来自远端引用。"""
    wt = _wt(repo, "4745b")
    with open(os.path.join(wt, "own.txt"), "w", encoding="utf-8") as f:
        f.write("work\n")
    _git(["add", "-A"], wt, check=True)
    _git(["commit", "-m", "fix: own change"], wt, check=True)
    head = _git(["rev-parse", "HEAD"], wt, check=True).stdout.strip()

    res = wg.archive_worktree_before_reset(wt, repo, "4745b", "coding",
                                           reason="task_terminal")
    assert res["ok"] is True and res["bundle_created"] is True, res
    assert res["bundle_scope"] == "unpushed"
    assert os.path.isfile(res["bundle_path"])
    assert repogit.bundle_verify(wt, res["bundle_path"])

    listed = _git(["bundle", "list-heads", res["bundle_path"]], wt, check=True).stdout
    assert head in listed
    assert repogit.latest_archived_bundle(repo, "4745b", "coding") == res["bundle_path"]


def _seed_snapshot(issue_dir, name, size, mtime):
    d = os.path.join(issue_dir, name)
    os.makedirs(d)
    with open(os.path.join(d, "worktree.bundle"), "wb") as f:
        f.write(b"x" * size)
    os.utime(d, (mtime, mtime))
    return d


def test_archive_threshold_defaults_to_free_space_ratio(tmp_path, monkeypatch):
    """未设 env：阈值 = min(默认基线, 可用空间 5%)。"""
    monkeypatch.delenv("SWEEPER_BUNDLE_MAX_BYTES", raising=False)
    monkeypatch.setattr(wg.shutil, "disk_usage",
                        lambda _p: SimpleNamespace(free=100 * 1024 ** 3))
    assert wg._archive_max_bytes(str(tmp_path)) == wg._ARCHIVE_MAX_DEFAULT_BYTES

    small = 10 * 1024 ** 3
    monkeypatch.setattr(wg.shutil, "disk_usage",
                        lambda _p: SimpleNamespace(free=small))
    assert wg._archive_max_bytes(str(tmp_path)) == int(
        small * wg._ARCHIVE_MAX_FREE_RATIO)


def test_archive_threshold_caps_env_by_free_space(tmp_path, monkeypatch):
    """env 超过可用空间 5% 时仍取 5%，不能突破盘空间约束。"""
    monkeypatch.setenv("SWEEPER_BUNDLE_MAX_BYTES", str(100 * 1024 ** 3))
    small = 10 * 1024 ** 3
    monkeypatch.setattr(wg.shutil, "disk_usage",
                        lambda _p: SimpleNamespace(free=small))
    assert wg._archive_max_bytes(str(tmp_path)) == int(
        small * wg._ARCHIVE_MAX_FREE_RATIO)


def test_archive_completion_applies_watermark(repo, monkeypatch):
    """归档成功后立即按水位淘汰旧快照，不等 sweeper 下一轮。"""
    root = wg.reset_archive_root(repo)
    busy = os.path.join(root, "9")
    old = _seed_snapshot(busy, "20261120T000000Z-cccc0001", 500, 1000)
    recent = _seed_snapshot(busy, "20261121T000000Z-cccc0002", 500, 1001)
    only = _seed_snapshot(os.path.join(root, "8"), "20261120T000000Z-dddd0001",
                          500, 900)
    monkeypatch.setenv("SWEEPER_BUNDLE_MAX_BYTES", "900")

    wt = _wt(repo, "4745c")
    with open(os.path.join(wt, "new.py"), "w", encoding="utf-8") as f:
        f.write("impl\n")
    res = wg.archive_worktree_before_reset(wt, repo, "4745c", "coding",
                                           reason="task_terminal")

    assert res["ok"] is True, res
    assert res.get("watermark_pruned", 0) >= 1, res
    assert not os.path.isdir(old), "最老快照先被淘汰"
    assert os.path.isdir(recent), "每 issue 最新一份受保护"
    assert os.path.isdir(only), "只有一个快照的 issue 受保护"
