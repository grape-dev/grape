"""Issue #3752：coding 会话工作目录挂载到非目标仓库，git 写入不可用。

覆盖（验收口径一一对应）：
- CWD ↔ 目标仓归属判定（工作区布局 / origin URL 取证；无证据放行）
- `inject_git_write_context`：错挂时注入 `GRAPE_GIT_REPO_MISMATCH*`，且不置只读/缺失标记
- `repo_session_mismatch_block`：开工前 fail-closed 阻断，文案含期望仓/实际仓/cwd
- `resolve_task_cwd`：任务行 cwd 缺失时由目标仓派生，不回退 worker 进程 cwd
- 跨仓派发（目标仓 ≠ 会话初始仓）回归：worker/direct 两入口建树门禁与守卫一致

现场（反馈 ID 387）：任务目标仓 github:yangaiwu/hello_kimi，会话 CWD 为 grape-arch4
（worker 自身检出目录），目标仓无 worktree、`GRAPE_GIT_WRITABLE=false`，
`grape git credential` 403（repo scope mismatch）——「CWD 错挂」被误读成「凭据不可用」。
"""
import inspect
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit


def _git(args, cwd):
    return subprocess.run(["git", "-C", str(cwd)] + args, capture_output=True, text=True)


def _init_repo(path, origin_url=""):
    os.makedirs(str(path), exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)],
                   capture_output=True, text=True)
    if origin_url:
        _git(["remote", "add", "origin", origin_url], path)
    return str(path)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """工作区根：{WORKSPACE_DIR}/{provider}/{owner}/{repo}[/...]。"""
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    return tmp_path / "ws"


def _target_worktree(ws, repo_key="gitcode:owner/repo", issue="3752", agent="coding"):
    provider, owner_repo = repo_key.split(":", 1)
    return os.path.join(str(ws), provider, owner_repo, "issues", str(issue), agent)


class TestRepoBindingStatus:
    def test_ok_for_target_issue_worktree(self, ws):
        wt = _init_repo(_target_worktree(ws))
        st = repogit.repo_binding_status("gitcode:owner/repo", wt)
        assert st["ok"] is True
        assert st["expected"] == "gitcode:owner/repo"
        assert st["actual"] == "gitcode:owner/repo"
        assert st["source"] == "path"
        assert st["reason"] == ""

    def test_detects_foreign_workspace_layout(self, ws):
        """目标仓 ≠ 会话初始仓：按工作区布局取证到的是另一个仓。"""
        foreign = _init_repo(os.path.join(str(ws), "gitcode", "other", "proj", "issues",
                                         "15", "coding"))
        st = repogit.repo_binding_status("github:yangaiwu/hello_kimi", foreign)
        assert st["ok"] is False
        assert st["expected"] == "github:yangaiwu/hello_kimi"
        assert st["actual"] == "gitcode:other/proj"
        assert st["reason"] == repogit.REPO_BINDING_REASON_OUTSIDE
        assert st["workdir"] == os.path.realpath(foreign)

    def test_detects_foreign_repo_by_origin_url(self, ws, tmp_path):
        """工作区之外的目录（worker 自身检出目录 grape-arch4）靠 origin URL 取证。"""
        foreign = _init_repo(tmp_path / "grape-arch4",
                             "https://gitcode.com/grape-dev/grape.git")
        st = repogit.repo_binding_status("github:yangaiwu/hello_kimi", foreign)
        assert st["ok"] is False
        assert st["actual"] == "grape-dev/grape"
        assert st["source"] == "origin"

    def test_no_evidence_passes(self, ws, tmp_path):
        """无任何归属证据（临时目录、无 .git）→ 不制造假阻断。"""
        scratch = tmp_path / "scratch"
        os.makedirs(str(scratch), exist_ok=True)
        st = repogit.repo_binding_status("github:yangaiwu/hello_kimi", str(scratch))
        assert st["ok"] is True
        assert st["source"] == "none"

    def test_missing_cwd(self):
        st = repogit.repo_binding_status("gitcode:owner/repo", "/nonexistent/xyz")
        assert st["ok"] is False
        assert st["reason"] == repogit.REPO_BINDING_REASON_MISSING

    def test_target_path_not_yet_created_is_ok(self, ws):
        """目标仓根的派生路径尚未建出来（direct 非 Issue 场景）→ 不算错挂，
        建树/物化由后续环节负责（避免守卫误伤正常单仓任务）。"""
        not_yet = os.path.join(str(ws), "gitcode", "owner", "repo", "issues", "1", "coding")
        assert not os.path.exists(not_yet)
        st = repogit.repo_binding_status("gitcode:owner/repo", not_yet)
        assert st["ok"] is True
        assert st["source"] == "path"

    @pytest.mark.parametrize("url,expect", [
        ("https://gitcode.com/owner/repo.git", "owner/repo"),
        ("https://github.com/owner/repo", "owner/repo"),
        ("git@github.com:owner/repo.git", "owner/repo"),
        ("ssh://git@gitlab-corp:2222/grp/sub/proj.git", "grp/sub/proj"),
        ("", ""),
        ("not-a-url", ""),
    ])
    def test_identity_from_clone_url(self, url, expect):
        assert repogit.identity_from_clone_url(url) == expect

    @pytest.mark.parametrize("url", [
        # QA M2（PR #2282 复审，2026-11-26）：本地路径形态 remote 的路径段是文件
        # 系统组件而非 host/owner/repo，旧逻辑切出的垃圾 owner/repo 直接喂给
        # fail-closed 归属守卫，误判即整任务 failed。必须返回 "" 走
        # 「无证据 → 仅告警不阻断」降级路径。
        "file:///srv/repos/owner/repo",          # file:// 绝对
        "file:///C:/repos/owner/repo",            # file:// Windows
        "/srv/repos/owner/repo",                 # POSIX 绝对（实测曾解析出 owner/repo）
        "C:\\repos\\owner\\repo",                # Windows 盘符
        "C:/repos/owner/repo",                   # Windows 盘符正斜杠
        "\\\\fileserver\\repos\\owner\\repo",    # UNC
        "./relative/repos/owner/repo",           # 相对路径
        "../repos/owner/repo",                   # 相对路径上溯
        "~/repos/owner/repo",                    # home 展开
    ])
    def test_local_path_remote_yields_no_identity(self, url):
        assert repogit.identity_from_clone_url(url) == "", (
            f"本地路径形态 remote {url!r} 不得解析出 owner/repo（垃圾值会误杀 #3752 守卫）"
        )

    def test_local_origin_does_not_fail_task(self, ws, tmp_path, monkeypatch):
        """端到端锁：origin 为本地路径的目录不得被 #3752 守卫判死（QA M2）。"""
        foreign = tmp_path / "foreign-repo"
        foreign.mkdir()
        (foreign / ".git").mkdir()
        r = subprocess.CompletedProcess(args=[], returncode=0,
                                         stdout="/srv/repos/owner/repo\n", stderr="")
        monkeypatch.setattr(repogit, "_run_git", lambda *a, **k: r)
        st = repogit.repo_binding_status("gitcode:other/expected", str(foreign))
        assert st["ok"] is True, (
            "本地路径 origin 取证不出归属（无证据）→ 守卫必须放行仅告警，不得 fail-closed 误杀"
        )
        assert st["source"] == "none"


class TestEnvInjection:
    def test_mismatch_injects_mismatch_env_and_blocks_readonly_marks(self, ws, tmp_path):
        foreign = _init_repo(tmp_path / "grape-arch4",
                             "https://gitcode.com/grape-dev/grape.git")
        env = {}
        prompt, status = repogit.inject_git_write_context(
            {"repo_key": "github:yangaiwu/hello_kimi", "agent_type": "coding",
             "issue_id": "#15", "worktree_dir": foreign}, env, "p")
        assert env["GRAPE_GIT_WRITABLE"] == "false"
        assert env["GRAPE_GIT_DIR"] == ""
        assert env["GRAPE_WORKTREE_DIR"] == ""
        assert env[repogit.REPO_MISMATCH_ENV] == "true"
        assert env[repogit.REPO_MISMATCH_EXPECTED_ENV] == "github:yangaiwu/hello_kimi"
        assert env[repogit.REPO_MISMATCH_ACTUAL_ENV] == "grape-dev/grape"
        # 错挂 ≠ 只读 ≠ 工作区缺失：这两个标记会误导 agent 与运维
        assert "GRAPE_GIT_READONLY" not in env
        assert "GRAPE_GIT_WORKSPACE_MISSING" not in env
        assert status["mode"] == "repo_mismatch"
        assert status["writable"] is False
        assert "repo scope mismatch" in prompt
        assert "yangaiwu/hello_kimi" in prompt

    def test_ok_worktree_keeps_writable_and_clears_mismatch(self, ws):
        wt = _init_repo(_target_worktree(ws))
        env = {repogit.REPO_MISMATCH_ENV: "true",
               repogit.REPO_MISMATCH_ACTUAL_ENV: "stale"}
        prompt, status = repogit.inject_git_write_context(
            {"repo_key": "gitcode:owner/repo", "agent_type": "coding",
             "issue_id": "#3752", "worktree_dir": wt}, env, "p")
        assert env["GRAPE_GIT_WRITABLE"] == "true"
        assert env["GRAPE_GIT_DIR"]
        assert [k for k in repogit._REPO_MISMATCH_ENVS if k in env] == []
        assert prompt == "p"

    def test_non_git_agent_is_noop(self):
        env = {}
        prompt, status = repogit.inject_git_write_context(
            {"repo_key": "github:yangaiwu/hello_kimi", "agent_type": "issue"}, env, "p")
        assert env == {}
        assert status == {}


class TestMismatchBlock:
    def test_blocks_foreign_cwd_with_diagnostics(self, ws, tmp_path):
        foreign = _init_repo(tmp_path / "grape-arch4",
                             "https://gitcode.com/grape-dev/grape.git")
        blocked = repogit.repo_session_mismatch_block(
            foreign, "github:yangaiwu/hello_kimi", "coding", 15, record=False)
        assert blocked and blocked.get("_started") is False
        err = blocked["_error"]
        assert "github:yangaiwu/hello_kimi" in err      # 期望仓
        assert "grape-dev/grape" in err                 # 实际仓
        assert os.path.realpath(foreign) in err         # cwd 路径
        assert "repo scope mismatch" in err

    def test_target_worktree_passes(self, ws):
        wt = _init_repo(_target_worktree(ws))
        assert repogit.repo_session_mismatch_block(
            wt, "gitcode:owner/repo", "coding", 3752, record=False) is None

    @pytest.mark.parametrize("agent", ["issue", "vod", "chat", ""])
    def test_non_git_agent_is_noop(self, ws, agent):
        assert repogit.repo_session_mismatch_block(
            "/nonexistent/xyz", "gitcode:owner/repo", agent, 1, record=False) is None

    def test_blocks_missing_cwd(self):
        blocked = repogit.repo_session_mismatch_block(
            "/nonexistent/xyz", "gitcode:owner/repo", "coding", 1, record=False)
        assert blocked and blocked.get("_started") is False


class TestResolveTaskCwd:
    def test_task_cwd_wins(self, ws):
        cwd, src = repogit.resolve_task_cwd(
            "gitcode:owner/repo", "coding", "#3752", "/tmp/explicit")
        assert (cwd, src) == ("/tmp/explicit", "task")

    def test_derives_issue_worktree_when_cwd_missing(self, ws, monkeypatch):
        """任务行 cwd 缺失：落目标仓 issues/<N>/<agent>，不是 worker 进程 cwd。"""
        monkeypatch.setattr(repogit.os, "getcwd", lambda: "/home/grape/grape-arch4")  # secrets-check: allow (fake path fixture)
        cwd, src = repogit.resolve_task_cwd(
            "github:yangaiwu/hello_kimi", "coding", "#15", "")
        assert src == "issue_worktree"
        assert cwd == repogit.issue_dir_for("github:yangaiwu/hello_kimi", "coding", "15")
        assert "grape-arch4" not in cwd
        assert "hello_kimi" in cwd

    def test_derives_repo_root_without_issue_number(self, ws, monkeypatch):
        cwd, src = repogit.resolve_task_cwd(
            "github:yangaiwu/hello_kimi", "coding", "#0", "")
        assert src == "repo_root"
        assert cwd.endswith(os.path.join("github", "yangaiwu", "hello_kimi"))

    def test_non_git_agent_falls_back_to_process_cwd(self, ws, monkeypatch):
        monkeypatch.setattr(repogit.os, "getcwd", lambda: "/tmp/worker-home")
        cwd, src = repogit.resolve_task_cwd(
            "github:yangaiwu/hello_kimi", "issue", "#15", "")
        assert (cwd, src) == ("/tmp/worker-home", "process")

    def test_remap_is_applied(self, ws):
        cwd, src = repogit.resolve_task_cwd(
            "gitcode:owner/repo", "coding", "#3752", "",
            remap=lambda p: p.replace("/home/grape", "/home/agent"))
        assert src == "issue_worktree"
        assert not cwd.startswith("/home/grape")


class TestCrossRepoDispatchRegression:
    """跨仓/关联仓派发（任务目标仓 ≠ 会话初始仓）端到端口径回归。"""

    def test_worker_binds_cwd_to_target_repo_before_git(self, ws, tmp_path, monkeypatch):
        """worker 侧：任务行无 cwd + 进程 cwd 是外仓 → 会话 cwd 派生到目标仓。"""
        foreign = _init_repo(tmp_path / "grape-arch4",
                             "https://gitcode.com/grape-dev/grape.git")
        monkeypatch.setattr(repogit.os, "getcwd", lambda: foreign)
        task = {"repo_key": "github:yangaiwu/hello_kimi", "agent_type": "coding",
                "issue_id": "#15", "cwd": ""}
        cwd, src = repogit.resolve_task_cwd(
            task["repo_key"], task["agent_type"], task["issue_id"], task["cwd"])
        assert src == "issue_worktree"
        assert cwd != foreign and "hello_kimi" in cwd
        # 真实执行链里该目录由 makedirs/worktree 落地；派生本身不创建目录
        os.makedirs(cwd, exist_ok=True)
        # 派生后的 cwd 属于目标仓，不会被归属守卫拦下
        assert repogit.repo_session_mismatch_block(
            cwd, task["repo_key"], task["agent_type"], 15, record=False) is None
        # 而沿用旧行为（进程 cwd）会被守卫拦住 —— 正是本单要消灭的形态
        blocked = repogit.repo_session_mismatch_block(
            foreign, task["repo_key"], task["agent_type"], 15, record=False)
        assert blocked and "repo scope mismatch" in blocked["_error"]

    def test_worker_entry_uses_repo_derived_cwd_and_guard(self):
        from src.domains.runtime.engine import agent as agent_mod
        src = inspect.getsource(agent_mod._execute_task_impl)
        assert "resolve_task_cwd" in src
        assert "repo_session_mismatch_block" in src
        # 建树门禁不得再依赖 issue_session_id（会话 id 缺失的派发也要建树）
        assert 'and task.get("issue_session_id")' not in src
        # 禁止回退到 worker 自身进程 cwd（旧写法 `_remap_cwd(task.get("cwd") or _os.getcwd())`）
        assert '_remap_cwd(task.get("cwd") or _os.getcwd())' not in src

    def test_direct_entry_gate_and_guard(self):
        from src.domains.runtime.engine import direct_executor
        src = inspect.getsource(direct_executor._execute_agent_inner)
        assert "repo_session_mismatch_block" in src
        assert "and _gnum and issue_session_id" not in src


class TestStageRecording:
    def test_repo_mismatch_stage_registered(self):
        assert repogit.WORKTREE_STAGE_REPO_MISMATCH in repogit._WORKTREE_STAGE_FAILURE_TEXT
        assert repogit.WORKTREE_STAGE_PRIORITY[repogit.WORKTREE_STAGE_REPO_MISMATCH] >= 1

    def test_block_records_failure_scene(self, ws, tmp_path):
        foreign = _init_repo(tmp_path / "grape-arch4",
                             "https://gitcode.com/grape-dev/grape.git")
        try:
            repogit.repo_session_mismatch_block(
                foreign, "github:yangaiwu/hello_kimi", "coding", 15)
            scene = repogit.worktree_last_failure(
                "github:yangaiwu/hello_kimi", issue_num=15, agent_type="coding")
            assert scene and scene.get("stage") == repogit.WORKTREE_STAGE_REPO_MISMATCH
        finally:
            repogit.clear_worktree_failure(
                "github:yangaiwu/hello_kimi", issue_num=15, agent_type="coding")


class TestTerminalCleanupGate:
    """QA Required（PR #2240 复审）：worker 终态回收门禁与建树门禁同口径。

    建树侧只按「git agent + Issue 号」判定（不再依赖 issue_session_id）；回收侧
    若仍以 issue_session_id 为门禁，无会话 id 的派发会留下 issues/<n>/<agent>
    只能等巡检 TTL 回收（direct 侧为 `if _num:`）。
    """

    def test_cleanup_runs_without_issue_session_id(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import agent
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        calls = []
        monkeypatch.setattr(repogit, "remove_issue_worktree_if_pushed",
                            lambda *a, **k: calls.append((a, k)) or True)
        monkeypatch.setattr(agent, "_get_task_token", lambda task: "")
        task = {"id": "t-3752", "repo_key": "gitcode:owner/repo",
                "agent_type": "coding", "issue_id": "#3752", "cwd": str(cwd)}
        agent._cleanup_task_workdir(task, {})
        assert calls, "无 issue_session_id 的 git 任务终态仍须回收 Issue worktree"
        args, kwargs = calls[0]
        assert args[0] == "gitcode:owner/repo"
        assert args[1] == "coding"
        assert args[2] == "3752"
        assert not kwargs.get("pr_number")

    def test_cleanup_gate_no_longer_depends_on_issue_session_id(self):
        from src.domains.runtime.engine import agent
        src = inspect.getsource(agent._cleanup_task_workdir)
        assert 'task.get("issue_session_id")' not in src
        assert "if _num:" in src


class TestOriginProbeNamedConstants:
    """PR #2282 B2 整改（架构守护 3.0，评论 203881764）：

    `git_origin_identity` 的祖先回溯深度与 origin 探测超时必须走具名常量
    （`_ANCESTOR_SCAN_MAX_DEPTH` / `_ORIGIN_PROBE_TIMEOUT`，带来源注释），
    与 `_GIT_WRITE_PROBE_TIMEOUT` / `_BRANCH_MIRROR_FETCH_TIMEOUT` 同口径；
    禁止裸数字回填（无来源魔鬼数字易被复制扩散）。
    """

    def test_origin_probe_uses_named_constants(self):
        src = inspect.getsource(repogit.git_origin_identity)
        assert "_ANCESTOR_SCAN_MAX_DEPTH" in src
        assert "_ORIGIN_PROBE_TIMEOUT" in src
        assert "range(8)" not in src
        assert "timeout=15" not in src

    def test_constants_defined_with_rationale(self):
        assert repogit._ANCESTOR_SCAN_MAX_DEPTH == 8
        assert repogit._ORIGIN_PROBE_TIMEOUT == 15
        module_src = inspect.getsource(
            inspect.getmodule(repogit.git_origin_identity))
        for name in ("_ANCESTOR_SCAN_MAX_DEPTH", "_ORIGIN_PROBE_TIMEOUT"):
            assert module_src.count(name) >= 2, (
                f"{name} 必须定义并至少被引用一次")

    def test_magic_number_audit_clean_on_repogit(self):
        """变更文件复跑 magic_number_audit 口径：git_origin_identity 无裸数字。"""
        src = inspect.getsource(repogit.git_origin_identity)
        import re
        # 除常量名外不得再出现非零裸整数（returncode != 0 判断除外）
        hits = [m.group() for m in re.finditer(r"(?<![\w.])\d+(?![\w.])", src)
                if m.group() != "0"]
        assert not hits, f"git_origin_identity 含裸数字: {hits}"
