"""Issue #6036：快照/检查点提交的敏感路径排除与凭据 fail-closed。

覆盖：
- 快照暂存排除 GIT_DIR（会话级 `.git-session`）、`.grape/` 运行时目录、
  `.grape-sess-*.tok` 会话 token，分支历史不出现这些路径。
- 暂存内容含凭据模式 → 扫描命中即中止（fail-closed），不产生提交。
- 工作区 exclude 登记幂等，且覆盖 token / `.grape/` / 会话 gitdir。
"""
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit
from src.domains.runtime.engine import worktree_guard as wg


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(["init", "-b", "main"], str(wt))
    _git(["config", "user.email", "test@example.com"], str(wt))
    _git(["config", "user.name", "Test User"], str(wt))
    (wt / "README.md").write_text("base\n", encoding="utf-8")
    _git(["add", "-A"], str(wt))
    _git(["commit", "-m", "init"], str(wt))
    return wt


def _head(wt):
    return _git(["rev-parse", "HEAD"], str(wt)).stdout.strip()


def _tree_paths(wt):
    out = _git(["ls-tree", "-r", "--name-only", "HEAD"], str(wt)).stdout
    return set(out.splitlines())


def test_snapshot_commit_excludes_gitdir_runtime_and_token(repo):
    # 模拟只读 gitdir 降级后工作区内自建/会话 gitdir 与运行时目录
    sess = repo / ".git-session"
    (sess / "objects").mkdir(parents=True)
    (sess / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (sess / "objects" / "junk").write_text("object blob\n", encoding="utf-8")
    (repo / ".grape").mkdir()
    (repo / ".grape" / "runtime.json").write_text("{}\n", encoding="utf-8")
    (repo / ".grape" / "docs").mkdir()
    (repo / ".grape" / "docs" / "asset.md").write_text("doc\n", encoding="utf-8")
    (repo / ".grape-sess-abcd1234.tok").write_text("tk_secret_value\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")

    res = wg.snapshot_commit(str(repo), "checkpoint: safe snapshot")
    assert res["ok"] and res["committed"], res
    paths = _tree_paths(repo)
    assert "src/app.py" in paths
    assert not any(p.startswith(".git-session/") for p in paths)
    assert any(p == ".grape/docs/asset.md" for p in paths)
    assert ".grape/runtime.json" not in paths
    assert not any(p.endswith(".tok") for p in paths)
    assert ".grape-sess-abcd1234.tok" not in paths


def test_snapshot_commit_fails_closed_on_credential(repo):
    before = _head(repo)
    (repo / "src").mkdir()
    leaked = repo / "src" / "leaked.py"
    leaked.write_text('TOKEN = "tk_' + "a" * 32 + '"\n', encoding="utf-8")

    res = wg.snapshot_commit(str(repo), "checkpoint: should abort")
    assert not res["ok"] and res.get("blocked"), res
    assert res["reason"] == "credential_detected", res
    assert res["hits"] and res["hits"][0]["path"] == "src/leaked.py"
    assert _head(repo) == before, "credential hit must not create a commit"
    # 暂存但不提交（保留现场，便于人工清理/轮换）
    assert "src/leaked.py" in _git(["diff", "--cached", "--name-only"], str(repo)).stdout


def test_snapshot_commit_clean_repo_reports_no_changes(repo):
    res = wg.snapshot_commit(str(repo), "checkpoint: noop")
    assert res["ok"] and not res["committed"]
    assert res["reason"] == "no_staged_changes"


def test_workspace_excludes_cover_token_and_runtime(repo):
    first = wg.ensure_workspace_git_excludes(str(repo))
    assert first["ok"], first
    second = wg.ensure_workspace_git_excludes(str(repo))
    assert second["ok"] and second["added"] == []
    text = open(first["path"], encoding="utf-8").read().splitlines()
    for pat in (".git-session/", ".grape/*", "!.grape/docs/",
                "!.grape/skills/", ".grape-sess-*.tok"):
        assert pat in text


def test_repogit_marker_exclude_registers_credentials(repo):
    repogit._write_workspace_marker(str(repo), "6036", "coding", baseline="main")
    repogit._exclude_marker_in_git(str(repo))
    path = _git(["rev-parse", "--git-path", "info/exclude"], str(repo)).stdout.strip()
    if not os.path.isabs(path):
        path = os.path.join(str(repo), path)
    lines = open(path, encoding="utf-8").read().splitlines()
    for pat in (".grape-sess-*.tok", ".grape/*", ".git-askpass.sh"):
        assert pat in lines

def test_snapshot_commit_allows_binary_files(repo):
    (repo / "assets").mkdir()
    (repo / "assets" / "blob.bin").write_bytes(b"\x00\x01\x02\xff")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print(2)\n", encoding="utf-8")
    res = wg.snapshot_commit(str(repo), "checkpoint: binary asset")
    assert res["ok"] and res["committed"], res
    assert "assets/blob.bin" in _tree_paths(repo)
