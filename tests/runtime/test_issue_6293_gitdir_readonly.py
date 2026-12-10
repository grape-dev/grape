"""Issue #6293（reland #2701）：只读 codebase 卷上 worktree gitdir 写不进去。

反馈现场错误面：
- `could not lock config file ...: Read-only file system`（git config 写 common config）
- `cannot open FETCH_HEAD: Read-only file system`（git fetch 写 per-worktree FETCH_HEAD）

覆盖：
- 探测面显式包含 config.lock / FETCH_HEAD，失败理由可与反馈原文对齐（证据面）；
  整卷只读时聚合 `surfaces=... errno=EROFS`；
- 只读降级状态结构化（reason_code / gitdir_mode / degraded）且日志可按字段检索；
- 复用 worktree 迁移失败时就地重建 gitdir（保留工作区文件），不直接降级复用；
  swap 前校验 update-ref/symbolic-ref rc 与 HEAD 对象可达（alternates 保留未推送
  提交），swap 后失败分支回写原 `.git` 指针；reason_code 细分
  rebuilt_head_preserved / rebuilt_head_from_base 且日志带 head_source/head_sha/base_branch；
- 只读 baseline 跳过 `fetch --prune`，仍作为只读对象库源返回；
- 只读 baseline 建树走会话可写 gitdir 降级路径，config/commit/push rc=0。
"""
import errno
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit


REPO_KEY = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _mock_readonly_prefix(monkeypatch, prefixes):
    """prefixes 下路径的 os.open 返回 EROFS（模拟只读挂载，仅影响 python 侧探测）。"""
    real_open = os.open
    if isinstance(prefixes, (str, bytes, os.PathLike)):
        prefixes = [prefixes]
    roots = tuple(os.path.abspath(str(p)) for p in prefixes)

    def _fake_open(path, flags, *args, **kwargs):
        target = os.path.abspath(str(path))
        if any(target == root or target.startswith(root + os.sep) for root in roots):
            raise OSError(errno.EROFS, "Read-only file system")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _fake_open)


def _mock_readonly_path(monkeypatch, path):
    """仅指定 path 的 os.open 返回 EROFS（精确命中单个探测点）。"""
    real_open = os.open
    target = os.path.abspath(str(path))

    def _fake_open(candidate, flags, *args, **kwargs):
        if os.path.abspath(str(candidate)) == target:
            raise OSError(errno.EROFS, "Read-only file system")
        return real_open(candidate, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _fake_open)


@pytest.fixture(autouse=True)
def _reset_status_cache():
    repogit._gitdir_status_cache.clear()
    yield
    repogit._gitdir_status_cache.clear()


@pytest.fixture
def upstream(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture
def worktree(upstream, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(upstream))
    wt = repogit.ensure_issue_worktree(REPO_KEY, "coding", "6293")
    assert wt and os.path.isdir(wt)
    _git(["config", "user.email", "agent@example.com"], wt)
    _git(["config", "user.name", "Agent"], wt)
    return wt


class TestProbeEvidenceSurface:
    def test_fetch_head_readonly_is_named(self, worktree, monkeypatch):
        gitdir = repogit.resolve_gitdir(worktree)
        fetch_head = os.path.join(gitdir, "FETCH_HEAD")
        with open(fetch_head, "w", encoding="utf-8") as f:
            f.write("")
        _mock_readonly_path(monkeypatch, fetch_head)
        ok, why = repogit.probe_git_write(gitdir)
        assert ok is False
        assert "FETCH_HEAD" in why, why
        # 探测不截断既有内容
        assert os.path.getsize(fetch_head) == 0

    def test_common_config_lock_readonly_is_named(self, worktree, monkeypatch):
        gitdir = repogit.resolve_gitdir(worktree)
        common = repogit.git_common_dir(gitdir)
        _mock_readonly_prefix(monkeypatch, common)
        ok, why = repogit.probe_common_write(common)
        assert ok is False
        assert "config lock" in why, why
        assert "Read-only" in why

    def test_index_lock_readonly_is_named(self, worktree, monkeypatch):
        # 单一写入面只读：失败理由带 index.lock 名称（不再回裸 strerror）。
        gitdir = repogit.resolve_gitdir(worktree)
        _mock_readonly_prefix(monkeypatch, gitdir)
        ok, why = repogit.probe_git_write(gitdir)
        assert ok is False
        assert "index.lock" in why, why
        assert "Read-only" in why

    def test_full_volume_readonly_aggregates_surfaces(self, worktree, monkeypatch):
        # 整卷只读（反馈现场）时 index.lock 先失败，探测对其余写入面再做带名探测并聚合。
        gitdir = repogit.resolve_gitdir(worktree)
        with open(os.path.join(gitdir, "FETCH_HEAD"), "w", encoding="utf-8") as f:
            f.write("a4b5c6 branch 'main' of upstream\n")
        with open(os.path.join(gitdir, "config.lock"), "w", encoding="utf-8") as f:
            f.write("")
        _mock_readonly_prefix(monkeypatch, gitdir)
        ok, why = repogit.probe_git_write(gitdir)
        assert ok is False
        assert "surfaces=index.lock" in why, why
        assert "FETCH_HEAD" in why, why
        assert "config.lock" in why, why
        assert "errno=EROFS" in why, why


class TestStructuredDegrade:
    def test_fully_readonly_worktree_status_fields(self, worktree, monkeypatch, caplog):
        _mock_readonly_prefix(monkeypatch, [worktree, repogit.resolve_gitdir(worktree)])
        with caplog.at_level("WARNING"):
            status = repogit.ensure_worktree_git_writable(REPO_KEY, worktree)

        assert status["writable"] is False
        assert status["mode"] == "readonly"
        assert status["gitdir_mode"] == "readonly"
        assert status["degraded"] is True
        assert status["reason_code"] == "worktree_readonly", status
        assert "READ-ONLY" in status["hint"]
        # 状态可按 worktree 读取（ensure_issue_worktree 返回路径字符串不变）。
        assert repogit.gitdir_status_for(worktree)["reason_code"] == "worktree_readonly"
        joined = "\n".join(r.getMessage() for r in caplog.records)
        assert "reason_code=worktree_readonly" in joined
        assert "worktree=" in joined

    def test_native_status_unchanged(self, worktree):
        before = repogit.resolve_gitdir(worktree)
        status = repogit.ensure_worktree_git_writable(REPO_KEY, worktree)
        assert status["writable"] is True
        assert status["mode"] == "native"
        assert status["gitdir_mode"] == "native"
        assert status["degraded"] is False
        assert status["reason_code"] == ""
        assert repogit.resolve_gitdir(worktree) == before

    def test_relocate_failure_reason_code_is_structured(self, worktree, monkeypatch):
        monkeypatch.setattr(
            repogit, "_relocate_gitdir_to_session",
            lambda *a, **kw: {"ok": False, "error": "cannot resolve worktree HEAD",
                              "reason_code": "cannot_resolve_head"})
        _mock_readonly_prefix(monkeypatch, [worktree, repogit.resolve_gitdir(worktree)])
        status = repogit.ensure_worktree_git_writable(REPO_KEY, worktree, base=str(worktree))
        assert status["writable"] is False
        assert status["reason_code"] == "cannot_resolve_head", status


class TestRebuildInPlaceDirect:
    def test_rebuild_preserves_untracked_and_head(self, worktree):
        keep = os.path.join(worktree, "keep.txt")
        with open(keep, "w", encoding="utf-8") as f:
            f.write("keep-me")
        head_before = _git(["rev-parse", "HEAD"], worktree).stdout.strip()
        base = repogit.repo_base_dir(REPO_KEY)
        result = repogit._rebuild_worktree_gitdir_in_place(
            REPO_KEY, worktree, base=base, branch="feat/issue-6293", base_branch="main")
        assert result["ok"] is True, result
        assert result["reason_code"] == "rebuilt_head_preserved", result
        assert result["head_source"] == "preserved"
        assert result["head_sha"] == head_before
        assert result["base_branch"] == "main"
        session = os.path.join(worktree, repogit._SESSION_GITDIR_NAME)
        assert repogit.resolve_gitdir(worktree) == session
        assert repogit.probe_git_write(session)[0] is True
        assert os.path.isfile(keep)
        assert _git(["rev-parse", "HEAD"], worktree).stdout.strip() == head_before

    def test_rebuild_from_base_reason_code_and_fields(self, worktree, monkeypatch):
        monkeypatch.setattr(repogit, "worktree_head_sha", lambda *a, **kw: "")
        base = repogit.repo_base_dir(REPO_KEY)
        result = repogit._rebuild_worktree_gitdir_in_place(
            REPO_KEY, worktree, base=base, branch="feat/issue-6293", base_branch="main")
        assert result["ok"] is True, result
        assert result["reason_code"] == "rebuilt_head_from_base", result
        assert result["head_source"] == "from_base"
        expected = _git(["rev-parse", "refs/heads/feat/issue-6293"], base).stdout.strip()
        assert result["head_sha"] == expected
        assert _git(["rev-parse", "HEAD"], worktree).stdout.strip() == expected

    def test_rebuild_unreachable_head_fails_before_swap(self, worktree, upstream,
                                                        tmp_path, monkeypatch):
        with open(os.path.join(worktree, "unpushed.txt"), "w", encoding="utf-8") as f:
            f.write("unpushed")
        assert _git(["add", "unpushed.txt"], worktree).returncode == 0
        assert _git(["commit", "-m", "unpushed work"], worktree).returncode == 0
        head_sha = _git(["rev-parse", "HEAD"], worktree).stdout.strip()
        alt_base = tmp_path / "alt-base"
        clone = subprocess.run(["git", "clone", "--bare", str(upstream), str(alt_base)],
                               capture_output=True, text=True)
        assert clone.returncode == 0, clone.stderr
        with open(os.path.join(worktree, ".git"), encoding="utf-8") as f:
            original = f.read()
        monkeypatch.setattr(repogit, "git_common_dir",
                            lambda gitdir: str(tmp_path / "gone-common"))
        result = repogit._rebuild_worktree_gitdir_in_place(
            REPO_KEY, worktree, base=str(alt_base), branch="feat/issue-6293",
            base_branch="main")
        assert result["ok"] is False, result
        assert result["reason_code"] == "rebuild_head_object_missing", result
        with open(os.path.join(worktree, ".git"), encoding="utf-8") as f:
            assert f.read() == original
        assert _git(["rev-parse", "HEAD"], worktree).stdout.strip() == head_sha

    def test_rebuild_reset_failure_rolls_back_pointer(self, worktree, monkeypatch):
        head_before = _git(["rev-parse", "HEAD"], worktree).stdout.strip()
        with open(os.path.join(worktree, ".git"), encoding="utf-8") as f:
            original = f.read()
        real_run = repogit._run_git

        def _fake_run(args, *a, **kw):
            if "reset" in args and "--mixed" in args:
                return subprocess.CompletedProcess(args, 128, "", "fatal: unable to read tree")
            return real_run(args, *a, **kw)

        monkeypatch.setattr(repogit, "_run_git", _fake_run)
        base = repogit.repo_base_dir(REPO_KEY)
        result = repogit._rebuild_worktree_gitdir_in_place(
            REPO_KEY, worktree, base=base, branch="feat/issue-6293", base_branch="main")
        assert result["ok"] is False, result
        assert result["reason_code"] == "index_rebuild_failed", result
        with open(os.path.join(worktree, ".git"), encoding="utf-8") as f:
            assert f.read() == original
        assert _git(["rev-parse", "HEAD"], worktree).stdout.strip() == head_before


class TestReuseRebuild:
    def test_reuse_rebuilds_gitdir_when_relocate_fails(self, worktree, monkeypatch):
        old_gitdir = repogit.resolve_gitdir(worktree)
        _mock_readonly_prefix(monkeypatch, old_gitdir)
        monkeypatch.setattr(
            repogit, "_relocate_gitdir_to_session",
            lambda *a, **kw: {"ok": False, "error": "cannot resolve worktree HEAD",
                              "reason_code": "cannot_resolve_head"})
        wt = repogit.ensure_issue_worktree(REPO_KEY, "coding", "6293")
        assert wt == worktree
        gitdir = repogit.resolve_gitdir(wt)
        assert gitdir == os.path.join(wt, repogit._SESSION_GITDIR_NAME), gitdir
        assert repogit.probe_git_write(gitdir)[0] is True
        status = repogit.gitdir_status_for(wt)
        assert status["writable"] is True
        assert status["mode"] == "rebuilt"
        assert status["reason_code"] == "rebuilt_head_preserved", status
        assert status["head_source"] == "preserved"
        assert status["head_sha"]
        assert status["base_branch"]
        # 重建后 git 写链路可用：add/commit/fetch/push 全 rc=0。
        with open(os.path.join(wt, "after-rebuild.txt"), "w", encoding="utf-8") as f:
            f.write("ok")
        assert _git(["add", "after-rebuild.txt"], wt).returncode == 0
        assert _git(["commit", "-m", "after rebuild"], wt).returncode == 0
        assert _git(["fetch", "origin"], wt).returncode == 0
        assert _git(["push", "origin", "HEAD:refs/heads/feat/issue-6293"],
                    wt).returncode == 0


class TestReadonlyBase:
    def test_readonly_base_skips_fetch(self, tmp_path, monkeypatch, upstream):
        monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
        monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(upstream))
        base = repogit.repo_base_dir(REPO_KEY)
        assert repogit.ensure_repo_base(REPO_KEY) == base and os.path.isdir(base)
        calls = []
        real_run = repogit._run_git

        def _record(args, *a, **kw):
            calls.append(list(args))
            return real_run(args, *a, **kw)

        real_probe = repogit.probe_path_writable

        def _probe(path):
            if os.path.abspath(str(path)) == os.path.abspath(base):
                return False, "Read-only file system"
            return real_probe(path)

        monkeypatch.setattr(repogit, "_run_git", _record)
        monkeypatch.setattr(repogit, "probe_path_writable", _probe)
        assert repogit.ensure_repo_base(REPO_KEY) == base
        assert not [c for c in calls if "fetch" in c], calls

    def test_readonly_add_builds_session_gitdir_and_writes_work(self, upstream, tmp_path,
                                                                monkeypatch):
        monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
        monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(upstream))
        real_run = repogit._run_git

        def _fake_run(args, *a, **kw):
            if "worktree" in args and "add" in args:
                return subprocess.CompletedProcess(
                    args, 128, "", "fatal: could not create directory: Read-only file system")
            return real_run(args, *a, **kw)

        monkeypatch.setattr(repogit, "_run_git", _fake_run)
        _mock_readonly_prefix(monkeypatch, repogit.repo_base_dir(REPO_KEY))
        wt = repogit.ensure_issue_worktree(REPO_KEY, "coding", "6293")
        assert wt and os.path.isdir(wt)
        gitdir = repogit.resolve_gitdir(wt)
        assert gitdir == os.path.join(wt, repogit._SESSION_GITDIR_NAME), gitdir
        assert _git(["config", "user.name", "Agent"], wt).returncode == 0
        assert _git(["config", "user.email", "agent@example.com"], wt).returncode == 0
        assert _git(["fetch", "origin"], wt).returncode == 0
        with open(os.path.join(wt, "readonly-base.txt"), "w", encoding="utf-8") as f:
            f.write("ok")
        assert _git(["add", "readonly-base.txt"], wt).returncode == 0
        assert _git(["commit", "-m", "readonly base write"], wt).returncode == 0
        assert _git(["push", "origin", "HEAD:refs/heads/feat/issue-6293"],
                    wt).returncode == 0


class TestSessionContext:
    def test_readonly_env_carries_reason_code(self, worktree, monkeypatch):
        _mock_readonly_prefix(monkeypatch, [worktree, repogit.resolve_gitdir(worktree)])
        env = {}
        prompt, status = repogit.inject_git_write_context(
            {"repo_key": REPO_KEY, "agent_type": "coding", "issue_id": "6293",
             "worktree_dir": worktree}, env, "base")
        assert status["writable"] is False
        assert env["GRAPE_GIT_WRITABLE"] == "false"
        assert env["GRAPE_GIT_READONLY_REASON_CODE"] == "worktree_readonly"
        assert env["GRAPE_GIT_DIR_MODE"] == "readonly"
        assert "READ-ONLY git session" in prompt

    def test_native_env_carries_gitdir_mode(self, worktree):
        env = {}
        _prompt, status = repogit.inject_git_write_context(
            {"repo_key": REPO_KEY, "agent_type": "coding", "issue_id": "6293",
             "worktree_dir": worktree}, env, "base")
        assert status["writable"] is True
        # #6148 proactive session-relocation：preset gitdir 落在共享基座内会被
        # 前置搬运会话 git 目录（mode=relocated，仍可写）——native 仅指未被搬
        # 动的直挂 gitdir，此处不再是可观察终态。
        assert env["GRAPE_GIT_DIR_MODE"] == "relocated"
        assert env["GRAPE_GIT_WRITABLE"] == "true"