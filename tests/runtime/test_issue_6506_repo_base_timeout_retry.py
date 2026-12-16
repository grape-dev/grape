"""Issue #6506：repo_base init/remote_add/fetch 超时进入总预算内有界退避重试。

覆盖验收：
- 单次超时后按递增窗口重试，重试次数不超过上限；
- 总尝试时长不超过 no_progress 预算（T_total = 阈值 - 看门狗余量）；
- 预算耗尽返回 GIT_FETCH_TIMEOUT，失败面含 timeout_attribution / hint /
  timeout_configured / timeout_effective / stderr / elapsed_sec；
- 凭据失败仍为 CREDENTIAL_*，不被超时归因覆盖。
"""
import subprocess

import pytest

from src.domains.runtime.engine import repogit


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, check=False,
                          capture_output=True, text=True)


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


def _timeout(args, timeout):
    return subprocess.CompletedProcess(
        ["git"] + list(args), repogit._GIT_TIMEOUT_RETURN_CODE, "",
        f"git subprocess timed out after {float(timeout):.0f}s")


def _capture_event_logs(monkeypatch):
    captured = []

    def _append(seq, logs):
        captured.append((seq, logs))

    monkeypatch.setattr("src.domains.runtime.event_store.append_event_agent_logs",
                        _append)
    return captured


class TestTimeoutInfo:
    def test_reports_configured_and_effective(self, monkeypatch):
        info = repogit.git_clone_timeout_info({"repo_key": "gitcode:o/r"})
        assert info["configured"] == repogit.DEFAULT_GIT_CLONE_TIMEOUT
        assert info["effective"] == repogit.DEFAULT_GIT_CLONE_TIMEOUT
        assert info["clamped"] is False

    def test_clamped_by_watchdog_is_visible(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "90")
        info = repogit.git_clone_timeout_info({})
        assert info["budget"] == 60.0
        assert info["effective"] == 60.0
        assert info["clamped"] is True


class TestRunGitRetryTimeout:
    def test_timeout_retries_with_escalating_window(self, monkeypatch):
        calls = []

        def _fake(args, **kw):
            calls.append(kw["timeout"])
            return _timeout(args, kw["timeout"])

        monkeypatch.setattr(repogit, "_run_git", _fake)
        monkeypatch.setattr(repogit.time, "sleep", lambda _s: None)
        # Test the retry mechanism with explicit count (default is 0 = disabled).
        r = repogit._run_git_retry(
            ["fetch"], timeout=120, retries=3,
            retry_on_timeout=True, timeout_budget=570, base_delay=0.01)
        assert r is not None and r.returncode == repogit._GIT_TIMEOUT_RETURN_CODE
        assert len(calls) == 3
        assert calls[0] == 120 and calls[1] == 180 and calls[2] == 270

    def test_total_budget_caps_attempts(self, monkeypatch):
        clock = {"t": 0.0}
        calls = []

        monkeypatch.setattr(repogit.time, "monotonic", lambda: clock["t"])
        monkeypatch.setattr(repogit.time, "sleep", lambda _s: None)

        def _fake(args, **kw):
            calls.append(kw["timeout"])
            clock["t"] += kw["timeout"]
            return _timeout(args, kw["timeout"])

        monkeypatch.setattr(repogit, "_run_git", _fake)
        r = repogit._run_git_retry(
            ["fetch"], timeout=120, retries=3, retry_on_timeout=True,
            timeout_budget=250, base_delay=0.01)
        assert r is not None and r.returncode == repogit._GIT_TIMEOUT_RETURN_CODE
        assert len(calls) == 2
        assert sum(calls) <= 250


class TestEnsureRepoBaseTimeoutRetry:
    def test_fetch_timeout_retries_then_reports_attribution(self, monkeypatch):
        captured = _capture_event_logs(monkeypatch)
        real_run = repogit._run_git
        fetch_calls = []
        monkeypatch.setattr(repogit.time, "sleep", lambda _s: None)

        def _run(args, **kw):
            if "fetch" in args:
                fetch_calls.append(kw.get("timeout"))
                return _timeout(args, kw.get("timeout") or 120)
            return real_run(args, **kw)

        monkeypatch.setattr(repogit, "_run_git", _run)
        # Enable retries for this integration test (default is 0 = disabled).
        monkeypatch.setattr(repogit, "DEFAULT_GIT_CLONE_TIMEOUT_RETRIES", 2)
        repogit.clear_worktree_failure()
        assert repogit.ensure_repo_base("gitcode:owner/repo", event_seq=650600) is None
        assert len(fetch_calls) == repogit.DEFAULT_GIT_CLONE_TIMEOUT_RETRIES + 1

        fail = [lg["data"] for _, logs in captured for lg in logs
                if lg["data"]["phase"] == "fail"]
        assert fail, captured
        data = fail[0]
        assert data["error_code"] == repogit.GIT_FETCH_TIMEOUT
        assert data["timeout_attribution"] in (
            repogit.GIT_FETCH_TIMEOUT_LARGE_REPO,
            repogit.GIT_FETCH_TIMEOUT_NETWORK,
            repogit.GIT_FETCH_TIMEOUT_UNKNOWN)
        assert "凭据" in data["hint"]
        assert data["timeout_configured"] == repogit.DEFAULT_GIT_CLONE_TIMEOUT
        assert data["timeout_effective"] == repogit.DEFAULT_GIT_CLONE_TIMEOUT
        assert "timed out" in data["stderr"]
        assert "elapsed_sec" in data

    def test_timeout_hint_explains_watchdog_clamp(self, monkeypatch):
        out = repogit.classify_fetch_timeout(
            repo_bytes=1 * 1024 ** 2, elapsed_sec=60,
            timeout_configured=240.0, timeout_effective=60.0)
        assert out["attribution"] == repogit.GIT_FETCH_TIMEOUT_NETWORK
        assert "看门狗" in out["hint"] and "60s" in out["hint"]
        assert out["timeout_configured"] == 240.0
        assert out["timeout_effective"] == 60.0

    def test_credential_failure_stays_credential(self, monkeypatch):
        captured = _capture_event_logs(monkeypatch)
        real_run = repogit._run_git
        fetch_calls = []

        def _run(args, **kw):
            if "fetch" in args:
                fetch_calls.append(args)
                return subprocess.CompletedProcess(
                    args, 128, "",
                    "fatal: unable to access 'https://gitcode.com/o/r.git/': "
                    "The requested URL returned error: 401")
            return real_run(args, **kw)

        monkeypatch.setattr(repogit, "_run_git", _run)
        repogit.clear_worktree_failure()
        assert repogit.ensure_repo_base("gitcode:owner/repo", event_seq=650601) is None
        assert len(fetch_calls) == 1, "凭据失败不进入超时退避重试"
        fail = [lg["data"] for _, logs in captured for lg in logs
                if lg["data"]["phase"] == "fail"]
        assert fail, captured
        data = fail[0]
        assert data["error_code"] == repogit.CREDENTIAL_TOKEN_REJECTED_UPSTREAM
        assert "timeout_attribution" not in data