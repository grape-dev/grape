"""Issue #5006：repo_base clone/fetch 独立超时、错误码分流与半成品清理。

覆盖验收：
- 基线超时/网络失败 → `GIT_FETCH_TIMEOUT` / `GIT_FETCH_NETWORK`，不再冒充
  `WORKSPACE_WORKTREE_CONFLICT`；
- 超时关系自洽：clone/fetch 超时按生效的 no_progress 阈值收敛，且超时不重试；
- 损坏/半成品 repo_base 才清理，有效缓存保留；
- repo_base 起止/失败写入事件 agent_logs；
- worktree add 真冲突仍由既有测试覆盖为 WORKSPACE_WORKTREE_CONFLICT。
"""
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit
from src.domains.runtime.engine import task_timeout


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
    monkeypatch.delenv(repogit.GRAPE_GIT_CLONE_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv("RUNTIME_NO_PROGRESS_TIMEOUT", raising=False)
    monkeypatch.delenv("GRAPE_TASK_TIMEOUT_CONFIG", raising=False)
    yield


class TestCloneTimeoutConfig:
    def test_default_is_shorter_than_watchdog(self):
        assert (repogit.git_clone_timeout({"repo_key": "gitcode:o/r"})
                == repogit.DEFAULT_GIT_CLONE_TIMEOUT)

    def test_effective_window_stays_below_the_watchdog(self):
        # 断言的是被测行为而不是配置算术：无论余量 env 调成多少，生效窗口都必须
        # 短于任务侧生效阈值，否则看门狗先判死（配置算术相减不是保证）。
        info = repogit.git_clone_timeout_info({"repo_key": "gitcode:o/r"})
        threshold, _src = task_timeout.no_progress_timeout_sec(
            {"repo_key": "gitcode:o/r"}, task_timeout.load_timeout_config())
        assert info["effective"] < float(threshold)

    def test_margin_env_override_is_honoured(self, monkeypatch):
        # 余量按调用解析（不在导入期定格）：调大余量必须立刻压缩生效窗口。
        monkeypatch.setenv("GRAPE_GIT_CLONE_WATCHDOG_MARGIN", "120")
        info = repogit.git_clone_timeout_info({"repo_key": "gitcode:o/r"})
        threshold, _src = task_timeout.no_progress_timeout_sec(
            {"repo_key": "gitcode:o/r"}, task_timeout.load_timeout_config())
        assert info["budget"] == pytest.approx(float(threshold) - 120.0)
        assert info["effective"] == min(repogit.resolve_clone_timeout(), info["budget"])
        assert info["effective"] < repogit.DEFAULT_GIT_CLONE_TIMEOUT

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv(repogit.GRAPE_GIT_CLONE_TIMEOUT_ENV, "240")
        assert repogit.git_clone_timeout({}) == 240.0

    def test_clamped_below_effective_watchdog(self, monkeypatch):
        # 生效阈值 90s → 前置步骤最多 90-30=60s，保证先于看门狗失败
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "90")
        assert repogit.git_clone_timeout({}) == 60.0


class TestGitTimeoutClassification:
    def test_run_git_timeout_returns_synthetic_result(self, monkeypatch):
        def _boom(*a, **kw):
            raise subprocess.TimeoutExpired(cmd="git fetch", timeout=120)

        monkeypatch.setattr(repogit.subprocess, "run", _boom)
        r = repogit._run_git(["fetch"], timeout=120)
        assert r is not None and r.returncode == 124
        assert "timed out after 120s" in r.stderr
        assert repogit.classify_repo_base_error(r) == repogit.GIT_FETCH_TIMEOUT
        assert repogit._is_git_timeout_result(r) is True

    def test_network_error_is_not_timeout(self):
        r = subprocess.CompletedProcess(
            ["git", "fetch"], 128, "",
            "fatal: unable to access 'https://github.com/o/r.git/': "
            "HTTP/2 stream 1 was not closed cleanly")
        assert repogit.classify_repo_base_error(r) == repogit.GIT_FETCH_NETWORK
        assert repogit._is_git_timeout_result(r) is False

    def test_retry_aborts_on_timeout(self, monkeypatch):
        calls = []

        def _fake_run(args, **kw):
            calls.append(args)
            return subprocess.CompletedProcess(args, 124, "",
                                               "git subprocess timed out after 120s")

        monkeypatch.setattr(repogit, "_run_git", _fake_run)
        r = repogit._run_git_retry(["fetch"], retries=3, abort_on_timeout=True)
        assert r is not None and r.returncode == 124
        assert len(calls) == 1, "超时不得重试放大到 3×120s"


class TestRepoBaseFailureCodes:
    def test_fetch_timeout_records_git_fetch_timeout(self, monkeypatch):
        real_run = repogit._run_git
        fetch_calls = []
        monkeypatch.setattr(repogit.time, "sleep", lambda _s: None)

        def _run(args, **kw):
            if "fetch" in args:
                fetch_calls.append(args)
                return subprocess.CompletedProcess(args, 124, "",
                                                   "git subprocess timed out after 120s")
            return real_run(args, **kw)

        monkeypatch.setattr(repogit, "_run_git", _run)
        # Enable retries for this integration test (default is 0 = disabled).
        monkeypatch.setattr(repogit, "DEFAULT_GIT_CLONE_TIMEOUT_RETRIES", 2)
        repogit.clear_worktree_failure()
        assert repogit.ensure_repo_base("gitcode:owner/repo") is None
        scene = repogit.worktree_last_failure("gitcode:owner/repo")
        assert scene["stage"] == repogit.WORKTREE_STAGE_BASE
        assert scene["error_code"] == repogit.GIT_FETCH_TIMEOUT
        _tok = type("T", (), {"token": "tk-local", "stage": "", "attribution": ""})()
        err = repogit.worktree_failure_error("gitcode:owner/repo", token_result=_tok)
        assert f"error_code={repogit.GIT_FETCH_TIMEOUT}" in err
        assert "WORKSPACE_WORKTREE_CONFLICT" not in err
        assert len(fetch_calls) == repogit.DEFAULT_GIT_CLONE_TIMEOUT_RETRIES + 1, \
            "超时在总预算内按上限重试，耗尽后失败（Issue #6506）"

    def test_unreachable_remote_records_git_fetch_network(self, monkeypatch):
        monkeypatch.setattr(repogit, "clone_url_for",
                            lambda repo_key: "/nonexistent/definitely-not-a-repo")
        repogit.clear_worktree_failure()
        assert repogit.ensure_repo_base("gitcode:owner/repo") is None
        scene = repogit.worktree_last_failure("gitcode:owner/repo")
        assert scene["stage"] == repogit.WORKTREE_STAGE_BASE
        assert scene["error_code"] == repogit.GIT_FETCH_NETWORK
        _tok = type("T", (), {"token": "tk-local", "stage": "", "attribution": ""})()
        err = repogit.worktree_failure_error("gitcode:owner/repo", token_result=_tok)
        assert f"error_code={repogit.GIT_FETCH_NETWORK}" in err
        assert "WORKSPACE_WORKTREE_CONFLICT" not in err


class TestRepoBaseIntegrity:
    def test_valid_cache_is_kept(self):
        base = repogit.ensure_repo_base("gitcode:owner/repo")
        assert base
        out = repogit.heal_repo_base_for_requeue("gitcode:owner/repo")
        assert out["action"] == "kept"
        assert os.path.isdir(base)

    def test_corrupt_base_is_cleaned(self):
        base = repogit.repo_base_dir("gitcode:owner/repo")
        os.makedirs(os.path.join(base, "refs"), exist_ok=True)
        with open(os.path.join(base, "junk.txt"), "w", encoding="utf-8") as f:
            f.write("half clone")
        assert repogit.repo_base_integrity("gitcode:owner/repo")["healthy"] is False
        out = repogit.heal_repo_base_for_requeue("gitcode:owner/repo")
        assert out["action"] == "cleaned"
        assert not os.path.exists(base)

    def test_corrupt_base_is_rebuilt_by_ensure(self):
        base = repogit.repo_base_dir("gitcode:owner/repo")
        os.makedirs(os.path.join(base, "refs"), exist_ok=True)
        got = repogit.ensure_repo_base("gitcode:owner/repo")
        assert got == base
        assert repogit.repo_base_integrity("gitcode:owner/repo")["healthy"] is True

    def test_missing_base_is_not_precreated(self):
        out = repogit.heal_repo_base_for_requeue("gitcode:owner/repo")
        assert out["action"] == "absent"
        assert not os.path.exists(repogit.repo_base_dir("gitcode:owner/repo"))


class TestRepoBaseEventLogs:
    def test_start_and_done_logged(self, monkeypatch):
        captured = []

        def _append(seq, logs):
            captured.append((seq, logs))

        monkeypatch.setattr("src.domains.runtime.event_store.append_event_agent_logs",
                            _append)
        assert repogit.ensure_repo_base("gitcode:owner/repo", event_seq=9001)
        phases = [lg["data"]["phase"] for _, logs in captured for lg in logs]
        assert phases[0] == "start" and "done" in phases

    def test_failure_logs_repo_key_elapsed_exit_code(self, monkeypatch):
        captured = []

        def _append(seq, logs):
            captured.append((seq, logs))

        monkeypatch.setattr("src.domains.runtime.event_store.append_event_agent_logs",
                            _append)
        monkeypatch.setattr(repogit, "clone_url_for",
                            lambda repo_key: "/nonexistent/definitely-not-a-repo")
        assert repogit.ensure_repo_base("gitcode:owner/repo", event_seq=9002) is None
        fail = [lg["data"] for _, logs in captured for lg in logs
                if lg["data"]["phase"] == "fail"]
        assert fail, captured
        assert fail[0]["repo_key"] == "gitcode:owner/repo"
        assert fail[0]["error_code"] == repogit.GIT_FETCH_NETWORK
        assert "elapsed_sec" in fail[0] and "git_exit" in fail[0]

class TestRequeueHealsRepoBase:
    def test_requeue_no_progress_checks_repo_base_before_requeue(self, monkeypatch):
        """Issue #5006 D：重排前按任务 repo_key 做 repo_base 完整性检查（损坏才清理）。"""
        import json
        from datetime import datetime, timezone
        from src.kernel.session_manager import db, db_lock
        from src.domains.runtime.engine import scheduler

        tid, seq = "t_i5006_heal", 95006
        rk = "gitcode:owner/repo"
        started = datetime.now(timezone.utc).isoformat()
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                "agent_type, status, prompt, cwd, skill_files, env_extra, skill, event_seq, "
                "started_at, errors, attempts, stream_ended, self_reported) "
                "VALUES (?,?,0,?,'coding','running','x','','{}','{}','coding',?,?,NULL,0,0,0)",
                (tid, "sess-" + tid, rk, seq, started))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
                "VALUES (?,?,?,'coding','running','A2A: → coding','')",
                (seq, rk, "a2a_event"))
            db.commit()

        seen = []
        monkeypatch.setattr(repogit, "heal_repo_base_for_requeue",
                            lambda repo_key: seen.append(repo_key) or {"action": "kept"})
        ok = scheduler._requeue_no_progress(tid, started, {
            "error_code": "NO_PROGRESS_REQUEUE", "silent_sec": 700, "threshold": 600})
        assert ok is True
        assert seen == [rk]

        with db_lock:
            row = db.cursor().execute(
                "SELECT status, errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()
            db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            db.cursor().execute("DELETE FROM events WHERE seq=?", (seq,))
            db.commit()
        assert row[0] == "queued"
        codes = [e.get("error_code") for e in json.loads(row[1] or "[]")
                 if isinstance(e, dict)]
        assert "NO_PROGRESS_REQUEUE" in codes
