"""Issue #2136：执行端工作区必须从基线重新物化并写入工作区身份。

覆盖 Spec（评论 207895674）验收项：
1. 任务开始事件/工作区标记包含 head_sha 与 submodule_status 字段；
2. 工作区 HEAD 与 origin/<baseline> 不一致（陈旧快照）时不再静默复用——
   纯落后（ahead==0）显式重物化到基线，重物化失败显式报错；
3. submodule 状态按显式策略执行并记录（默认 empty，可选 init），无沉默沿用；
4. 有本地未推送提交（ahead>0）不按陈旧快照重建，交给既有 preserve+rebase 自愈。

夹具为真实本地 git（bare mirror + 本地源仓），零网络。
"""
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit

REPO = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    monkeypatch.delenv(repogit.WORKSPACE_SUBMODULE_STRATEGY_ENV, raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    yield


def _advance(git_src, text):
    (git_src / "a.txt").write_text(text, encoding="utf-8")
    _git(["add", "-A"], str(git_src))
    _git(["commit", "-m", f"base -> {text}"], str(git_src))
    return _git(["rev-parse", "HEAD"], str(git_src)).stdout.strip()


def _wt(agent="coding", num="2136", **kw):
    wt = repogit.ensure_issue_worktree(REPO, agent, num, **kw)
    assert wt, "ensure_issue_worktree 应成功预置 worktree"
    return wt


class TestWorkspaceIdentity:
    def test_marker_records_head_and_submodule_status(self):
        wt = _wt()
        marker = repogit.read_workspace_identity(wt)
        assert marker["head_sha"], "工作区身份必须记录 head_sha"
        assert marker["head_sha"] == repogit.worktree_head_sha(wt)
        assert marker["baseline_branch"] == "main"
        assert marker["head_matches_baseline"] is True
        assert marker["head_contains_baseline"] is True
        assert marker["submodule_strategy"] == repogit.SUBMODULE_STRATEGY_EMPTY
        assert marker["submodule_status"] == ""

    def test_identity_includes_advanced_baseline_sha(self, git_src):
        wt = _wt()
        base_tip = _advance(git_src, "v2")
        repogit.ensure_repo_base(REPO)
        st = repogit.workspace_baseline_state(wt, "main", fetch=True)
        assert st["baseline_sha"] == base_tip
        assert st["contains_baseline"] is False
        assert st["behind"] == 1

    def test_merge_workspace_identity_into_event_payload(self, monkeypatch):
        from src.domains.runtime.routes import runtime as rt
        calls = []
        monkeypatch.setattr(
            "src.domains.runtime.event_store.merge_event_payload",
            lambda seq, extra: calls.append((seq, extra)) or True)
        ident = {"head_sha": "abc", "submodule_status": ""}
        assert rt._merge_workspace_identity({"event_seq": 42}, ident) is True
        assert calls == [(42, {
            "workspace_identity": ident,
            "head_sha": "abc",
            "submodule_status": "",
        })]
        # 空身份/无 event_seq 不得造出空审计字段，且返回 False 供调用方告警
        assert rt._merge_workspace_identity({"event_seq": 42}, {}) is False
        assert rt._merge_workspace_identity({}, ident) is False
        assert len(calls) == 1

    def test_read_workspace_identity_missing_marker_returns_empty(self, tmp_path):
        assert repogit.read_workspace_identity(str(tmp_path / "absent")) == {}

    def test_task_start_payload_carries_workspace_identity(self):
        import asyncio
        from src.domains.runtime.engine.client import RuntimeClient

        client = RuntimeClient("http://localhost:1", "token")
        calls = []

        async def _fake(method, path, body):
            calls.append((method, path, body))
            return {"status": "running"}

        client._request = _fake
        ident = {"head_sha": "abc", "submodule_status": ""}
        asyncio.run(client.task_start("t1", ident))
        assert calls == [("POST", "/api/runtime/tasks/t1/start",
                          {"workspace_identity": ident})]
        asyncio.run(client.task_start("t1"))
        assert calls[-1] == ("POST", "/api/runtime/tasks/t1/start", {})


class TestStaleBaselineRematerialize:
    def test_pure_behind_worktree_is_rematerialized(self, git_src):
        wt = _wt()
        old_head = repogit.worktree_head_sha(wt)
        base_tip = _advance(git_src, "v2")
        repogit.ensure_repo_base(REPO)
        # 模拟跨任务复用的陈旧快照：HEAD 被人为退回旧基线段
        _git(["reset", "--hard", old_head], wt)
        st = repogit.ensure_workspace_baseline_materialized(
            REPO, wt, "main", issue_num="2136", agent_type="coding")
        assert st["rematerialized"] is True
        assert st["head_sha"] == base_tip
        assert st["contains_baseline"] is True
        with open(os.path.join(wt, "a.txt"), encoding="utf-8") as f:
            assert f.read() == "v2"

    def test_stale_worktree_repaired_by_ensure_issue_worktree(self, git_src):
        wt = _wt()
        old_head = repogit.worktree_head_sha(wt)
        base_tip = _advance(git_src, "v2")
        _git(["reset", "--hard", old_head], wt)
        wt2 = _wt()
        assert wt2 == wt
        assert repogit.worktree_head_sha(wt2) == base_tip
        with open(os.path.join(wt2, "a.txt"), encoding="utf-8") as f:
            assert f.read() == "v2"

    def test_ahead_commits_aligned_by_preserve_rebase(self, git_src):
        wt = _wt()
        with open(os.path.join(wt, "local.txt"), "w", encoding="utf-8") as f:
            f.write("local")
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "local"], wt)
        local_sha = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        base_tip = _advance(git_src, "v2")
        repogit.ensure_repo_base(REPO)
        st = repogit.ensure_workspace_baseline_materialized(
            REPO, wt, "main", issue_num="2136", agent_type="coding")
        assert st["rematerialized"] is True
        assert st["contains_baseline"] is True
        assert st["behind"] == 0
        assert os.path.isfile(os.path.join(wt, "local.txt")), "本地提交不得被丢弃"
        assert repogit.worktree_head_sha(wt) != local_sha, "本地提交应 rebase 到新基线之上"
        with open(os.path.join(wt, "a.txt"), encoding="utf-8") as f:
            assert f.read() == "v2"
        assert base_tip

    def test_diverged_without_branch_defers_to_baseline_gate(self, git_src):
        wt = _wt()
        with open(os.path.join(wt, "local.txt"), "w", encoding="utf-8") as f:
            f.write("local")
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "local"], wt)
        _advance(git_src, "v2")
        repogit.ensure_repo_base(REPO)
        _git(["checkout", "--detach", "HEAD"], wt)
        st = repogit.ensure_workspace_baseline_materialized(
            REPO, wt, "main", issue_num="2136", agent_type="coding")
        assert st["skipped"] is True
        assert st["reason"] == "diverged_no_branch"
        assert repogit.worktree_head_sha(wt)
        assert os.path.isfile(os.path.join(wt, "local.txt")), "detached 分叉不得 reset 丢提交"

    def test_unresolved_baseline_raises_explicit_error(self):
        wt = _wt()
        with pytest.raises(repogit.WorkspaceBaselineError) as ei:
            repogit.ensure_workspace_baseline_materialized(
                REPO, wt, "no-such-baseline", issue_num="2136", agent_type="coding")
        assert ei.value.reason == "stale_baseline_unresolved"


class TestSubmoduleStrategy:
    def test_default_strategy_is_explicit_empty(self, monkeypatch):
        monkeypatch.delenv(repogit.WORKSPACE_SUBMODULE_STRATEGY_ENV, raising=False)
        assert repogit.workspace_submodule_strategy() == repogit.SUBMODULE_STRATEGY_EMPTY

    def test_env_strategy_init(self, monkeypatch):
        monkeypatch.setenv(repogit.WORKSPACE_SUBMODULE_STRATEGY_ENV, "init")
        assert repogit.workspace_submodule_strategy() == repogit.SUBMODULE_STRATEGY_INIT

    def test_invalid_env_falls_back_to_empty(self, monkeypatch):
        monkeypatch.setenv(repogit.WORKSPACE_SUBMODULE_STRATEGY_ENV, "bogus")
        assert repogit.workspace_submodule_strategy() == repogit.SUBMODULE_STRATEGY_EMPTY

    def test_no_submodules_is_noop_and_recorded(self):
        wt = _wt()
        out = repogit.apply_workspace_submodule_strategy(wt)
        assert out["strategy"] == repogit.SUBMODULE_STRATEGY_EMPTY
        assert out["applied"] is False
        assert out["reason"] == "no_submodules"
        assert out["status"]["present"] is False

class TestSubmoduleExplicitDecision:
    def test_empty_strategy_removes_initialized_submodule_content(self, git_src, tmp_path):
        sub = tmp_path / "sub"
        sub.mkdir()
        _git(["init", "-b", "main"], str(sub))
        _git(["config", "user.email", "test@example.com"], str(sub))
        _git(["config", "user.name", "Test User"], str(sub))
        (sub / "s.txt").write_text("sub", encoding="utf-8")
        _git(["add", "-A"], str(sub))
        _git(["commit", "-m", "sub init"], str(sub))
        add = _git(["-c", "protocol.file.allow=always", "submodule", "add",
                    str(sub), "libs/sub"], str(git_src))
        assert add.returncode == 0, add.stderr
        _git(["commit", "-m", "add submodule"], str(git_src))

        wt = _wt()
        assert os.path.isfile(os.path.join(wt, ".gitmodules"))
        init = _git(["-c", "protocol.file.allow=always", "submodule",
                     "update", "--init"], wt)
        assert init.returncode == 0, init.stderr
        assert os.path.isfile(os.path.join(wt, "libs", "sub", "s.txt"))

        out = repogit.apply_workspace_submodule_strategy(wt)
        assert out["strategy"] == repogit.SUBMODULE_STRATEGY_EMPTY
        assert out["applied"] is True
        assert out["ok"] is True
        assert not os.path.isfile(os.path.join(wt, "libs", "sub", "s.txt")), \
            "empty 策略必须清空旧的 submodule 内容，不得沉默沿用"
        ident = repogit.workspace_identity(
            wt, base_branch="main", submodule=out)
        assert ident["submodule_applied"] is True
        assert ident["submodule_strategy"] == repogit.SUBMODULE_STRATEGY_EMPTY

    def test_skip_mode_keeps_initialized_submodule_content(self, git_src, tmp_path):
        sub = tmp_path / "sub"
        sub.mkdir()
        _git(["init", "-b", "main"], str(sub))
        _git(["config", "user.email", "test@example.com"], str(sub))
        _git(["config", "user.name", "Test User"], str(sub))
        (sub / "s.txt").write_text("sub", encoding="utf-8")
        _git(["add", "-A"], str(sub))
        _git(["commit", "-m", "sub init"], str(sub))
        add = _git(["-c", "protocol.file.allow=always", "submodule", "add",
                    str(sub), "libs/sub"], str(git_src))
        assert add.returncode == 0, add.stderr
        _git(["commit", "-m", "add submodule"], str(git_src))

        wt = _wt()
        init = _git(["-c", "protocol.file.allow=always", "submodule",
                     "update", "--init"], wt)
        assert init.returncode == 0, init.stderr
        assert os.path.isfile(os.path.join(wt, "libs", "sub", "s.txt"))

        out = repogit.apply_workspace_submodule_strategy(wt, skip=True)
        assert out["skipped"] is True
        assert out["applied"] is False
        assert out["reason"] == "skipped_mode"
        assert os.path.isfile(os.path.join(wt, "libs", "sub", "s.txt")), \
            "skip 模式（inspector/author-PR/PR-head）不得清空被审工作区 submodule 内容"
        ident = repogit.workspace_identity(
            wt, base_branch="main", submodule=out)
        assert ident["submodule_applied"] is False


def _add_submodule(git_src, tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    _git(["init", "-b", "main"], str(sub))
    _git(["config", "user.email", "test@example.com"], str(sub))
    _git(["config", "user.name", "Test User"], str(sub))
    (sub / "s.txt").write_text("sub", encoding="utf-8")
    _git(["add", "-A"], str(sub))
    _git(["commit", "-m", "sub init"], str(sub))
    add = _git(["-c", "protocol.file.allow=always", "submodule", "add",
                str(sub), "libs/sub"], str(git_src))
    assert add.returncode == 0, add.stderr
    _git(["commit", "-m", "add submodule"], str(git_src))


class TestSubmoduleStatusParsing:
    def test_status_lists_real_paths_not_sha_describe_blob(self, git_src, tmp_path):
        _add_submodule(git_src, tmp_path)
        wt = _wt()
        init = _git(["-c", "protocol.file.allow=always", "submodule",
                     "update", "--init"], wt)
        assert init.returncode == 0, init.stderr

        st = repogit.workspace_submodule_status(wt)
        assert st["present"] is True
        assert "libs/sub" in st["initialized"], (
            f"initialized 应存真实路径，实际={st['initialized']}")
        for path in st["initialized"]:
            assert "libs/sub" == path
            assert "(" not in path and " " not in path, (
                f"路径字段不得夹带 sha/describe：{path!r}")


class TestUnknownAheadFailsClosed:
    def test_unknown_ahead_does_not_hard_reset(self, tmp_path):
        wt = _wt()
        head_before = repogit.worktree_head_sha(wt)
        unknown = {
            "head_sha": head_before, "baseline_branch": "main",
            "baseline_sha": "deadbeef", "ahead": -1, "behind": -1,
            "contains_baseline": False, "matches": False, "reason": "",
            "fetch_ok": True, "fetch_error": "",
        }
        orig = repogit.workspace_baseline_state
        orig_ro = repogit.readonly_errno_reason
        try:
            repogit.workspace_baseline_state = lambda *a, **k: dict(unknown)
            repogit.readonly_errno_reason = lambda *a, **k: ""
            with pytest.raises(repogit.WorkspaceBaselineError) as ei:
                repogit.ensure_workspace_baseline_materialized(
                    REPO, wt, "main", issue_num="2136", agent_type="coding")
            assert ei.value.reason == "stale_baseline_ahead_unknown"
        finally:
            repogit.workspace_baseline_state = orig
            repogit.readonly_errno_reason = orig_ro
        assert repogit.worktree_head_sha(wt) == head_before, \
            "ahead 未知（rev-list 失败）时不得 reset --hard，避免丢未推送提交"


class TestQaWorktreeSubmoduleSkip:
    def test_ensure_issue_worktree_qa_keeps_submodule_content(self, git_src, tmp_path):
        """qa（inspector）重建工位不得 deinit 被审工作区 submodule 内容。"""
        _add_submodule(git_src, tmp_path)
        wt = _wt(agent="qa")
        init = _git(["-c", "protocol.file.allow=always", "submodule",
                     "update", "--init"], wt)
        assert init.returncode == 0, init.stderr
        assert os.path.isfile(os.path.join(wt, "libs", "sub", "s.txt"))

        wt2 = _wt(agent="qa")
        assert wt2 == wt
        assert os.path.isfile(os.path.join(wt2, "libs", "sub", "s.txt")), \
            "qa 模式 submodule skip 失效：重建工位清空了被审内容"

    def _run_identity_execute(self, tmp_path, monkeypatch, client, ident):
        import asyncio
        from src.domains.runtime.engine import agent as runtime_agent

        wt = str(tmp_path / "wt")
        os.makedirs(wt, exist_ok=True)

        def _stream(*args, **kwargs):
            yield ("reasoning", "thinking...")
            yield ("done", {"exit_code": 0, "text": "ok", "oc_session_id": ""})

        class _Usage:
            engine = ""

            def __init__(self, *a, **k):
                pass

            def start(self):
                pass

            def feed(self, *a, **k):
                pass

            def finish(self, *a, **k):
                return []

        monkeypatch_fields = {
            "resolve_task_cwd": lambda *a, **k: (wt, "task"),
            "ensure_issue_worktree": lambda *a, **k: wt,
            "ensure_agents_md_present": lambda *a, **k: {"restored": False},
            "read_workspace_pr_head": lambda *a, **k: {},
            "read_workspace_identity": lambda *a, **k: ident,
            "repo_session_mismatch_block": lambda *a, **k: None,
            "begin_workspace_lease": lambda *a, **k: None,
            "inject_git_write_context": lambda *a, **k: ("", {}),
        }
        for _name, _fn in monkeypatch_fields.items():
            monkeypatch.setattr(repogit, _name, _fn)
        monkeypatch.setattr("src.domains.runtime.engine.executor.stream_runtime", _stream)
        monkeypatch.setattr("src.domains.runtime.engine.usage_collect.UsageCollector", _Usage)
        monkeypatch.setattr(runtime_agent, "_materialize_worker_skill",
                            lambda task, env, prompt, skill_dir: prompt)
        monkeypatch.setattr(runtime_agent, "_normalize_prompt_skill_path",
                            lambda task, env, prompt, skill_dir: prompt)

        async def _gate(*a, **k):
            return None

        async def _materialize(*a, **k):
            return None

        monkeypatch.setattr(runtime_agent, "_skill_consistency_gate", _gate)
        monkeypatch.setattr(runtime_agent, "_materialize_files", _materialize)
        monkeypatch.setattr(runtime_agent, "_submit_linked_repo_prs",
                            lambda *a, **k: None)
        monkeypatch.setattr(runtime_agent, "_worker_server_url_reachable",
                            lambda *a, **k: False)

        from src.domains.runtime.engine import dependency_check, session_tmpdir
        from src.domains.runtime.engine import cli_env_guard
        monkeypatch.setattr(dependency_check, "validate_task_dependencies",
                            lambda *a, **k: None)
        monkeypatch.setattr(dependency_check, "validate_workspace_execution_env",
                            lambda *a, **k: None)
        monkeypatch.setattr(session_tmpdir, "ensure_session_tmpdir",
                            lambda *a, **k: None)
        monkeypatch.setattr(cli_env_guard, "check_git_identity",
                            lambda *a, **k: {"status": "ok"})

        task = {
            "id": "t-2136-wire", "cwd": wt, "agent_type": "coding",
            "repo_key": REPO, "issue_id": "#2136", "prompt": "p",
            "env_extra": "{}", "skill": "coding", "server_url": "http://127.0.0.1:3000",
        }
        return asyncio.run(runtime_agent._execute_task(client, task, "oc-worker"))

    def test_worker_execute_task_delivers_identity_on_non_exec_event(self, git_src, tmp_path, monkeypatch):
        """接线级：引擎只产出 reasoning（非 step_start/text/tool_use）时，
        `_execute_task` 仍须在首个事件随 task_start 投递工作区身份。"""
        ident = {"head_sha": "abc123", "submodule_status": ""}

        class _Client:
            def __init__(self):
                self.start_calls = []

            async def get_task_env(self, tid):
                return {"GRAPE_SERVER_URL": "http://127.0.0.1:3000"}

            async def task_start(self, tid, workspace_identity=None):
                self.start_calls.append((tid, workspace_identity))
                return {"status": "running"}

            async def report_messages(self, tid, batch):
                return True

        client = _Client()
        result = self._run_identity_execute(tmp_path, monkeypatch, client, ident)
        assert isinstance(result, dict)
        ident_calls = [c for c in client.start_calls if c[1] == ident]
        assert ident_calls, (
            f"首个非执行事件未投递身份，task_start 调用={client.start_calls}")

    def test_worker_execute_task_retries_identity_when_task_start_returns_none(self, git_src, tmp_path, monkeypatch):
        """task_start 返回 None（网络/4xx 未抛异常）= 投递失败：不得置已投递，
        收尾补投须重试成功，并显式告警避免身份静默丢失。"""
        ident = {"head_sha": "abc123", "submodule_status": ""}

        class _Client:
            def __init__(self):
                self.start_calls = []

            async def get_task_env(self, tid):
                return {"GRAPE_SERVER_URL": "http://127.0.0.1:3000"}

            async def task_start(self, tid, workspace_identity=None):
                self.start_calls.append((tid, workspace_identity))
                if len(self.start_calls) == 1:
                    return None
                return {"status": "running"}

            async def report_messages(self, tid, batch):
                return True

        client = _Client()
        result = self._run_identity_execute(tmp_path, monkeypatch, client, ident)
        assert isinstance(result, dict) and not result.get("_error"), result
        ident_calls = [c for c in client.start_calls if c[1] == ident]
        assert len(ident_calls) == 2, (
            f"返回 None 后应保留未投递状态并在收尾补投，task_start 调用={client.start_calls}")

    def test_worker_execute_task_survives_identity_delivery_exception(self, git_src, tmp_path, monkeypatch):
        """task_start 抛异常（身份写入失败）只告警，不得把任务判失败。"""
        ident = {"head_sha": "abc123", "submodule_status": ""}

        class _Client:
            def __init__(self):
                self.start_calls = []

            async def get_task_env(self, tid):
                return {"GRAPE_SERVER_URL": "http://127.0.0.1:3000"}

            async def task_start(self, tid, workspace_identity=None):
                self.start_calls.append((tid, workspace_identity))
                raise RuntimeError("network boom")

            async def report_messages(self, tid, batch):
                return True

        client = _Client()
        result = self._run_identity_execute(tmp_path, monkeypatch, client, ident)
        assert isinstance(result, dict) and not result.get("_error"), result
        assert result.get("exit_code") == 0
        ident_calls = [c for c in client.start_calls if c[1] == ident]
        assert len(ident_calls) == 2, (
            f"异常后仍应在收尾补投一次，task_start 调用={client.start_calls}")
