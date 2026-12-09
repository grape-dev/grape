"""Issue #5176：coding 会话 Maven 缓存落 workspace + 工作区前置 fail-closed。

覆盖：
- Maven 本地仓库/wrapper home 收敛到 ``<workdir>/.m2``（可写、跨命令复用）；
- 保留任务已有 MAVEN_OPTS，去重 ``-Dmaven.repo.local``；
- 已声明且可写的 MAVEN_USER_HOME 沿用，只读的改落 workspace；
- 种子缓存幂等预热常用依赖（复制缺失项、跳过已存在、缺失种子不阻断）；
- 非 Maven 项目零副作用；
- dependency_check 在 gitdir/Maven 缓存不可写时前置显式失败并给降级指引。
"""
import os

import pytest

from src.domains.runtime.engine import workspace_cache_env as wce
from src.domains.runtime.engine.dependency_check import (
    DependencyError,
    validate_workspace_execution_env,
)


def _maven_project(tmp_path):
    work = tmp_path / "wt"
    work.mkdir()
    (work / "pom.xml").write_text("<project/>", encoding="utf-8")
    return work


class TestInjectMavenEnv:
    def test_points_repo_and_user_home_to_workspace(self, tmp_path):
        work = _maven_project(tmp_path)
        env = {}
        wce.inject_maven_workspace_env(env, str(work))
        repo = str(work / ".m2" / "repository")
        assert f"-Dmaven.repo.local={repo}" in env["MAVEN_OPTS"]
        assert env["MAVEN_USER_HOME"] == str(work / ".m2")
        assert env["GRAPE_MAVEN_REPO_LOCAL"] == repo
        assert env["GRAPE_MAVEN_USER_HOME"] == str(work / ".m2")
        assert env.get("GRAPE_MAVEN_REPO_READONLY") is None

    def test_preserves_existing_maven_opts_and_dedupes(self, tmp_path):
        work = _maven_project(tmp_path)
        env = {"MAVEN_OPTS": "-Xmx512m"}
        wce.inject_maven_workspace_env(env, str(work))
        wce.inject_maven_workspace_env(env, str(work))
        assert env["MAVEN_OPTS"].startswith("-Xmx512m")
        assert env["MAVEN_OPTS"].count("-Dmaven.repo.local=") == 1

    def test_empty_workdir_no_side_effect(self):
        env = {}
        wce.inject_maven_workspace_env(env, "")
        assert env == {}

    def test_respects_writable_declared_home(self, tmp_path, monkeypatch):
        work = _maven_project(tmp_path)
        declared = tmp_path / "custom-m2"
        declared.mkdir()
        env = {"MAVEN_USER_HOME": str(declared)}
        monkeypatch.setattr(wce, "_probe_path_writable", lambda p: (True, ""))
        wce.inject_maven_workspace_env(env, str(work))
        assert env["MAVEN_USER_HOME"] == str(declared)
        assert f"{declared / 'repository'}" in env["MAVEN_OPTS"]

    def test_readonly_home_marked(self, tmp_path, monkeypatch):
        work = _maven_project(tmp_path)
        monkeypatch.setattr(
            wce, "_probe_path_writable",
            lambda p: (False, "Read-only file system"))
        env = {}
        wce.inject_maven_workspace_env(env, str(work))
        assert env["GRAPE_MAVEN_REPO_READONLY"] == "true"
        assert "Read-only" in env["GRAPE_MAVEN_REPO_READONLY_REASON"]

    def test_readonly_declared_user_home_rewritten_to_workspace(self, tmp_path, monkeypatch):
        work = _maven_project(tmp_path)
        declared = "/root/.m2"

        def _probe(path):
            return (False, "Read-only file system") if path == declared else (True, "")

        monkeypatch.setattr(wce, "_probe_path_writable", _probe)
        env = {"MAVEN_USER_HOME": declared}
        wce.inject_maven_workspace_env(env, str(work))
        ws_home = str(work / ".m2")
        # 进程级 MAVEN_USER_HOME 必须改写为可写的工作区，否则 ./mvnw 仍写只读 /root/.m2/wrapper
        assert env["MAVEN_USER_HOME"] == ws_home
        assert env["GRAPE_MAVEN_USER_HOME"] == ws_home
        assert f"-Dmaven.repo.local={work / '.m2' / 'repository'}" in env["MAVEN_OPTS"]
        assert env.get("GRAPE_MAVEN_REPO_READONLY") is None


class TestMaybeInject:
    def test_non_maven_project_untouched(self, tmp_path):
        work = tmp_path / "plain"
        work.mkdir()
        env = {}
        out = wce.maybe_inject_maven_env(env, str(work))
        assert out["applicable"] is False
        assert env == {}

    def test_maven_project_applicable(self, tmp_path):
        work = _maven_project(tmp_path)
        env = {}
        out = wce.maybe_inject_maven_env(env, str(work))
        assert out["applicable"] is True
        assert out["readonly"] is False
        assert env["GRAPE_MAVEN_REPO_LOCAL"]


class TestPreseed:
    def _seed(self, root, deps):
        for rel in deps:
            d = root / "repository" / rel
            d.mkdir(parents=True)
            (d / "artifact.jar").write_text("jar", encoding="utf-8")

    def _seed_home(self, root, rels):
        # 真实布局：wrapper 发行版缓存位于 <MAVEN_USER_HOME>/wrapper，不在 repository/ 下
        for rel in rels:
            d = root / rel
            d.mkdir(parents=True)
            (d / "wrapper.jar").write_text("jar", encoding="utf-8")

    def test_default_seed_uses_real_repository_and_home_layout(self, tmp_path):
        work = _maven_project(tmp_path)
        seed = tmp_path / "seed"
        self._seed(seed, ["com/h2database/h2"])
        self._seed_home(seed, ["wrapper"])
        env = {}
        wce.inject_maven_workspace_env(env, str(work))
        out = wce.preseed_maven_repo(env, str(work), seed_home=str(seed))
        assert out["seeded"] is True
        assert sorted(out["copied"]) == ["com/h2database/h2", "wrapper"]
        assert (work / ".m2" / "repository" / "com/h2database/h2" / "artifact.jar").is_file()
        # wrapper 落在 <workdir>/.m2/wrapper（= MAVEN_USER_HOME/wrapper），而非 repository/wrapper
        assert (work / ".m2" / "wrapper" / "wrapper.jar").is_file()
        assert not (work / ".m2" / "repository" / "wrapper").exists()

    def test_copies_missing_dependencies(self, tmp_path):
        work = _maven_project(tmp_path)
        seed = tmp_path / "seed"
        self._seed(seed, ["com/h2database/h2"])
        env = {}
        wce.inject_maven_workspace_env(env, str(work))
        out = wce.preseed_maven_repo(env, str(work),
                                     seed_home=str(seed),
                                     deps=["com/h2database/h2"])
        assert out["seeded"] is True
        assert out["copied"] == ["com/h2database/h2"]
        assert (work / ".m2" / "repository" / "com/h2database/h2" / "artifact.jar").is_file()

    def test_idempotent_skips_existing(self, tmp_path):
        work = _maven_project(tmp_path)
        seed = tmp_path / "seed"
        self._seed_home(seed, ["wrapper"])
        env = {}
        wce.inject_maven_workspace_env(env, str(work))
        deps = [("home", "wrapper")]
        wce.preseed_maven_repo(env, str(work), seed_home=str(seed), deps=deps)
        out = wce.preseed_maven_repo(env, str(work), seed_home=str(seed), deps=deps)
        assert out["copied"] == []
        assert out["seeded"] is False

    def test_missing_seed_does_not_raise(self, tmp_path):
        work = _maven_project(tmp_path)
        env = {}
        wce.inject_maven_workspace_env(env, str(work))
        out = wce.preseed_maven_repo(env, str(work),
                                     seed_home=str(tmp_path / "absent"))
        assert out["seeded"] is False

    def test_missing_dep_recorded(self, tmp_path):
        work = _maven_project(tmp_path)
        seed = tmp_path / "seed"
        (seed / "repository").mkdir(parents=True)
        env = {}
        wce.inject_maven_workspace_env(env, str(work))
        out = wce.preseed_maven_repo(env, str(work), seed_home=str(seed),
                                     deps=["com/missing/artifact"])
        assert out["missing"] == ["com/missing/artifact"]


class TestWorkspacePreflight:
    def _task(self, agent="coding"):
        return {"id": "t-5176", "agent_type": agent, "issue_id": "issue-5176"}

    def test_ok_when_writable(self):
        env = {"GRAPE_GIT_WRITABLE": "true"}
        validate_workspace_execution_env(self._task(), env)

    def test_missing_workspace_fails(self):
        env = {"GRAPE_GIT_WORKSPACE_MISSING": "true"}
        with pytest.raises(DependencyError) as ei:
            validate_workspace_execution_env(self._task(), env)
        assert "missing" in str(ei.value).lower()

    def test_conflict_fails(self):
        env = {"GRAPE_GIT_WORKSPACE_CONFLICT": "true",
               "GRAPE_GIT_WORKSPACE_ERROR_CODE": "WORKSPACE_WORKTREE_CONFLICT"}
        with pytest.raises(DependencyError) as ei:
            validate_workspace_execution_env(self._task(), env)
        assert "WORKSPACE_WORKTREE_CONFLICT" in str(ei.value)

    def test_repo_mismatch_fails(self):
        env = {"GRAPE_GIT_REPO_MISMATCH": "true"}
        with pytest.raises(DependencyError):
            validate_workspace_execution_env(self._task(), env)

    def test_coding_readonly_gitdir_fails_with_hint(self):
        env = {"GRAPE_GIT_WRITABLE": "false",
               "GRAPE_GIT_READONLY_REASON": "EROFS: Read-only file system"}
        with pytest.raises(DependencyError) as ei:
            validate_workspace_execution_env(self._task("coding"), env)
        assert "force-with-lease" in str(ei.value)

    def test_qa_readonly_gitdir_allowed(self):
        env = {"GRAPE_GIT_WRITABLE": "false"}
        validate_workspace_execution_env(self._task("qa"), env)

    def test_maven_readonly_fails_with_hint(self):
        env = {"GRAPE_GIT_WRITABLE": "true",
               "GRAPE_MAVEN_REPO_READONLY": "true",
               "GRAPE_MAVEN_REPO_LOCAL": "/ws/.m2/repository"}
        with pytest.raises(DependencyError) as ei:
            validate_workspace_execution_env(self._task("coding"), env)
        assert "maven" in str(ei.value).lower()

    def test_non_git_agent_noop(self):
        validate_workspace_execution_env(
            {"id": "t", "agent_type": "chat"},
            {"GRAPE_GIT_WORKSPACE_MISSING": "true"})

class TestWorkspaceLocalGitdir:
    """Issue #5176：worktree gitdir 主动迁入会话工作区（sandbox workspace-write 友好）。"""

    def _git(self, args, cwd):
        import subprocess
        return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)

    def _make_worktree(self, tmp_path, monkeypatch, flag):
        from src.domains.runtime.engine import repogit
        src = tmp_path / "src"
        src.mkdir()
        self._git(["init", "-b", "main"], str(src))
        self._git(["config", "user.email", "test@example.com"], str(src))
        self._git(["config", "user.name", "Test User"], str(src))
        (src / "a.txt").write_text("v1", encoding="utf-8")
        self._git(["add", "-A"], str(src))
        self._git(["commit", "-m", "init"], str(src))
        monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
        monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
        monkeypatch.setenv("GRAPE_GITDIR_IN_WORKSPACE", flag)
        wt = repogit.ensure_issue_worktree("gitcode:owner/repo", "coding", "5176")
        assert wt and os.path.isdir(wt)
        return repogit, wt

    def test_gitdir_relocated_into_workspace_when_enabled(self, tmp_path, monkeypatch):
        repogit, wt = self._make_worktree(tmp_path, monkeypatch, "1")
        gitdir = repogit.resolve_gitdir(wt)
        assert os.path.realpath(gitdir).startswith(os.path.realpath(wt) + os.sep)
        assert not repogit._gitdir_outside_worktree(wt, gitdir)

    def test_gitdir_kept_when_disabled(self, tmp_path, monkeypatch):
        repogit, wt = self._make_worktree(tmp_path, monkeypatch, "0")
        gitdir = repogit.resolve_gitdir(wt)
        assert repogit._gitdir_outside_worktree(wt, gitdir)

    def test_relocation_failure_fails_closed(self, tmp_path, monkeypatch):
        # 先在开关关闭时建树，使 gitdir 位于会话工作区之外（真实触发迁移的形态）。
        repogit, wt = self._make_worktree(tmp_path, monkeypatch, "0")
        gitdir = repogit.resolve_gitdir(wt)
        assert repogit._gitdir_outside_worktree(wt, gitdir)
        monkeypatch.setenv("GRAPE_GITDIR_IN_WORKSPACE", "1")
        monkeypatch.setattr(
            repogit, "_relocate_gitdir_to_session",
            lambda *a, **kw: {"ok": False, "error": "clone --shared failed"})

        status = repogit.ensure_worktree_git_writable("gitcode:owner/repo", wt)

        # 迁移失败后原 gitdir 仍在工作区外，sandbox 仍拒绝写入 → 必须 fail-closed，
        # 不得继续标 writable=True/mode=native 放行（QA Should-fix / AC1/AC4）。
        assert status["writable"] is False
        assert status["mode"] == "readonly"
        assert "relocation failed" in status["reason"]
        assert status["hint"]
        # 原始 gitdir 未被切换（迁移失败保持原布局）
        assert repogit.resolve_gitdir(wt) == gitdir

        env = {}
        _prompt, _status = repogit.inject_git_write_context(
            {"repo_key": "gitcode:owner/repo", "agent_type": "coding",
             "issue_id": "5176", "worktree_dir": wt}, env, "base prompt")
        assert env["GRAPE_GIT_WRITABLE"] == "false"
        assert env["GRAPE_GIT_READONLY"] == "true"
        # 交付型 agent 的前置检查据 GRAPE_GIT_WRITABLE=false 显式失败并给降级指引。
        with pytest.raises(DependencyError) as exc:
            validate_workspace_execution_env(
                {"id": "t-5176", "agent_type": "coding"}, env)
        assert "not writable" in str(exc.value)
