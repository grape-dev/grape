"""Issue #6036：快照/检查点提交的敏感路径排除与凭据 fail-closed。

覆盖：
- 快照暂存排除 GIT_DIR（会话级 `.git-session`）、`.grape/` 运行时目录、
  `.grape-sess-*.tok` 会话 token，分支历史不出现这些路径。
- 暂存内容含凭据模式 → 扫描命中即中止（fail-closed），不产生提交。
- 工作区 exclude 登记幂等，且覆盖 token / `.grape/` / 会话 gitdir。
"""
import json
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


def test_scan_blocks_utf16_encoded_credential(repo):
    """UTF-16 编码的 tk_ 凭据不能被 NUL 跳过（验收 #2 fail-closed）。"""
    before = _head(repo)
    (repo / "src").mkdir()
    leaked = repo / "src" / "leaked_utf16.py"
    leaked.write_text('TOKEN = "tk_' + "c" * 32 + '"\n', encoding="utf-16")

    res = wg.snapshot_commit(str(repo), "checkpoint: utf16 credential")
    assert not res["ok"] and res.get("blocked"), res
    assert res["reason"] == "credential_detected", res
    assert any(h["path"] == "src/leaked_utf16.py" for h in res["hits"]), res
    assert _head(repo) == before, "utf-16 credential must not create a commit"


def test_scan_blocks_credential_past_five_mb(repo):
    """>5MB 文本尾部的凭据也必须被扫到（旧实现截断 5MB 会漏检）。"""
    before = _head(repo)
    (repo / "src").mkdir()
    leaked = repo / "src" / "huge.txt"
    padding = b"a" * (5 * 1024 * 1024 + 64)
    leaked.write_bytes(padding + b'\nTOKEN = "tk_' + b"d" * 32 + b'"\n')

    res = wg.snapshot_commit(str(repo), "checkpoint: tail credential")
    assert not res["ok"] and res.get("blocked"), res
    assert res["reason"] == "credential_detected", res
    assert any(h["path"] == "src/huge.txt" for h in res["hits"]), res
    assert _head(repo) == before, "tail credential must not create a commit"


def test_scan_fails_closed_when_blob_exceeds_scan_limit(repo, monkeypatch):
    """超出可完整扫描上限时阻断，而不是跳过内容放行。"""
    monkeypatch.setattr(wg, "_MAX_SCAN_BYTES", 16)
    (repo / "src").mkdir()
    (repo / "src" / "big.txt").write_text("x" * 64, encoding="utf-8")

    res = wg.snapshot_commit(str(repo), "checkpoint: oversize blob")
    assert not res["ok"] and res.get("blocked"), res
    assert res["reason"] == "credential_scan_failed", res


def test_snapshot_commit_with_real_session_gitdir(tmp_path, monkeypatch):
    """验收 #3：`.git` 指针文件 → 真实会话 gitdir 下快照仍可用（非假目录）。"""
    base = tmp_path / "base"
    base.mkdir()
    _git(["init", "-b", "main"], str(base))
    _git(["config", "user.email", "test@example.com"], str(base))
    _git(["config", "user.name", "Test User"], str(base))
    (base / "README.md").write_text("base\n", encoding="utf-8")
    _git(["add", "-A"], str(base))
    _git(["commit", "-m", "init"], str(base))

    wt = tmp_path / "wt"
    wt.mkdir()
    session = wt / ".git-session"
    cloned = _git(["clone", "--bare", "--shared", str(base), str(session)], str(tmp_path))
    assert cloned.returncode == 0, cloned.stderr
    monkeypatch.setattr(repogit, "clone_url_for",
                        lambda repo_key: "https://example.invalid/x.git")
    err = repogit._prepare_session_gitdir("owner/repo", str(session), str(wt))
    assert err == "", err
    (wt / ".git").write_text(f"gitdir: {session}\n", encoding="utf-8")
    assert _git(["rev-parse", "--git-dir"], str(wt)).returncode == 0
    reset = _git(["reset", "--hard", "-q", "HEAD"], str(wt))
    assert reset.returncode == 0, reset.stderr

    exclude = (session / "info" / "exclude").read_text(encoding="utf-8").splitlines()
    for pat in (".git-session/", ".grape/*", "!.grape/docs/",
                "!.grape/skills/", ".grape-sess-*.tok"):
        assert pat in exclude, pat

    (wt / "src").mkdir()
    (wt / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")
    (wt / ".grape").mkdir()
    (wt / ".grape" / "runtime.json").write_text("{}\n", encoding="utf-8")
    (wt / ".grape" / "docs").mkdir()
    (wt / ".grape" / "docs" / "asset.md").write_text("doc\n", encoding="utf-8")
    (wt / ".grape-sess-abcd1234.tok").write_text("tk_secret\n", encoding="utf-8")

    res = wg.snapshot_commit(str(wt), "checkpoint: session gitdir")
    assert res["ok"] and res["committed"], res
    paths = _tree_paths(wt)
    assert "src/app.py" in paths
    assert any(p == ".grape/docs/asset.md" for p in paths)
    assert ".grape/runtime.json" not in paths
    assert not any(p.startswith(".git-session/") for p in paths)
    assert not any(p.endswith(".tok") for p in paths)


def _linked_repo(tmp_path, name="linked"):
    path = tmp_path / name
    path.mkdir()
    _git(["init", "-b", "feat/issue-6036"], str(path))
    _git(["config", "user.email", "test@example.com"], str(path))
    _git(["config", "user.name", "Test User"], str(path))
    (path / "README.md").write_text("base\n", encoding="utf-8")
    _git(["add", "-A"], str(path))
    _git(["commit", "-m", "init"], str(path))
    return path


def _linked_worktrees_env(repo, token):
    return {
        "GRAPE_LINKED_WORKTREES": json.dumps(
            [{"repo_key": "acme/linked", "dir": str(repo), "branch": "main"}]),
        "BOT_USERNAME": "grape_bot",
        "GRAPE_SESSION_TOKEN": token,
    }


def test_worker_linked_pr_blocked_before_commit(tmp_path, monkeypatch, caplog):
    """agent.py linked-repo 自动提交：凭据扫描阻断时不 commit/push。"""
    from src.domains.runtime.engine import agent

    repo = _linked_repo(tmp_path)
    token = "tk_" + "e" * 32
    (repo / "src").mkdir()
    (repo / "src" / "leak.txt").write_text(f"token={token}\n", encoding="utf-8")
    before = _head(repo)
    task = {"agent_type": "coding", "issue_id": "issue-6036"}
    env = _linked_worktrees_env(repo, token)
    monkeypatch.setattr(agent, "_get_task_token", lambda task: "")

    with caplog.at_level("WARNING"):
        agent._submit_linked_repo_prs(task, env)

    assert _head(repo) == before, "blocked staging must not commit"
    results = task.get("_linked_pr_results") or []
    assert results and results[0]["status"] == "failed", results
    assert "credential" in results[0]["reason"], results
    assert "staging blocked" in caplog.text


def test_direct_linked_pr_blocked_before_commit(tmp_path, caplog):
    """event_pipeline.py linked-repo 自动提交：凭据扫描阻断时不 commit/push。"""
    from src.domains.runtime.pipeline import event_pipeline

    repo = _linked_repo(tmp_path)
    token = "tk_" + "f" * 32
    (repo / "src").mkdir()
    (repo / "src" / "leak.txt").write_text(f"token={token}\n", encoding="utf-8")
    before = _head(repo)
    env = _linked_worktrees_env(repo, token)

    with caplog.at_level("WARNING"):
        event_pipeline._submit_direct_linked_prs(env, "acme/linked", "issue-6036")

    assert _head(repo) == before, "blocked staging must not commit"
    assert "staging blocked" in caplog.text
