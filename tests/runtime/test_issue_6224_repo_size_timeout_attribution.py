"""Issue #6224：repo_base 仓库规模透出与超时「大仓慢 / 网络慢」区分归因。

覆盖验收：
- 基线 fetch/clone 成功/超时事件日志带目标仓库规模（repo_bytes）；
- 超时错误码仍为 GIT_FETCH_TIMEOUT，另按体积/拉取进度区分 large_repo / network；
- 阈值可经 GRAPE_GIT_LARGE_REPO_BYTES 覆盖；
- 既有超时/凭据归因语义不变（另见 test_issue_5006 / test_issue_6100）。
"""
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit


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
    monkeypatch.delenv(repogit.GRAPE_GIT_LARGE_REPO_BYTES_ENV, raising=False)
    monkeypatch.delenv("RUNTIME_NO_PROGRESS_TIMEOUT", raising=False)
    monkeypatch.delenv("GRAPE_TASK_TIMEOUT_CONFIG", raising=False)
    yield


def _capture_event_logs(monkeypatch):
    captured = []

    def _append(seq, logs):
        captured.append((seq, logs))

    monkeypatch.setattr("src.domains.runtime.event_store.append_event_agent_logs",
                        _append)
    return captured


def _timeout_fetch(monkeypatch):
    real_run = repogit._run_git
    monkeypatch.setattr(repogit.time, "sleep", lambda _s: None)

    def _run(args, **kw):
        if "fetch" in args:
            return subprocess.CompletedProcess(
                args, repogit._GIT_TIMEOUT_RETURN_CODE, "",
                "git subprocess timed out after 120s")
        return real_run(args, **kw)

    monkeypatch.setattr(repogit, "_run_git", _run)


class TestRepoScale:
    def test_dir_size_bytes_sums_files(self, tmp_path):
        d = tmp_path / "d"
        (d / "sub").mkdir(parents=True)
        (d / "a.bin").write_bytes(b"x" * 10)
        (d / "sub" / "b.bin").write_bytes(b"y" * 20)
        assert repogit._dir_size_bytes(str(d)) == 30
        assert repogit._dir_size_bytes(str(tmp_path / "missing")) == 0

    def test_done_event_logs_repo_bytes(self, monkeypatch):
        captured = _capture_event_logs(monkeypatch)
        assert repogit.ensure_repo_base("gitcode:owner/repo", event_seq=96224)
        done = [lg["data"] for _, logs in captured for lg in logs
                if lg["data"]["phase"] == "done"]
        assert done, captured
        assert done[0]["repo_bytes"] is not None and done[0]["repo_bytes"] > 0


class TestFetchTimeoutAttribution:
    def test_parse_receiving_objects_progress(self):
        text = ("Receiving objects:  42% (420/1000), 512.00 MiB | 4.00 MiB/s\n"
                "Receiving objects:  63% (630/1000), 700.50 MiB | 5.00 MiB/s")
        assert repogit._parse_fetch_progress_bytes(text) == int(700.5 * 1024 ** 2)

    def test_large_repo_is_attributed_by_bytes(self):
        out = repogit.classify_fetch_timeout(
            repo_bytes=300 * 1024 ** 2, elapsed_sec=120)
        assert out["attribution"] == repogit.GIT_FETCH_TIMEOUT_LARGE_REPO
        assert "GRAPE_GIT_CLONE_TIMEOUT" in out["hint"]

    def test_network_is_attributed_below_threshold(self):
        out = repogit.classify_fetch_timeout(
            repo_bytes=2 * 1024 ** 2, elapsed_sec=120)
        assert out["attribution"] == repogit.GIT_FETCH_TIMEOUT_NETWORK
        assert "网络" in out["hint"]

    def test_large_repo_is_attributed_by_fetch_progress(self):
        stderr = "Receiving objects:  80% (800/1000), 400.00 MiB | 1.0 MiB/s"
        out = repogit.classify_fetch_timeout(repo_bytes=0, elapsed_sec=120,
                                             stderr=stderr)
        assert out["attribution"] == repogit.GIT_FETCH_TIMEOUT_LARGE_REPO
        assert out["fetch_bytes"] == 400 * 1024 ** 2

    def test_timeout_preserves_partial_progress(self, monkeypatch):
        def _boom(*a, **kw):
            raise subprocess.TimeoutExpired(
                cmd="git fetch", timeout=120,
                stderr=b"Receiving objects:  80% (800/1000), 400.00 MiB | 1.0 MiB/s")

        monkeypatch.setattr(repogit.subprocess, "run", _boom)
        r = repogit._run_git(["fetch", "--progress"], timeout=120)
        assert r is not None and r.returncode == repogit._GIT_TIMEOUT_RETURN_CODE
        assert "Receiving objects" in r.stderr
        out = repogit.classify_fetch_timeout(
            repo_bytes=0, elapsed_sec=120, stderr=r.stderr)
        assert out["attribution"] == repogit.GIT_FETCH_TIMEOUT_LARGE_REPO

    def test_unknown_when_size_unavailable(self):
        out = repogit.classify_fetch_timeout(repo_bytes=None, elapsed_sec=120)
        assert out["attribution"] == repogit.GIT_FETCH_TIMEOUT_UNKNOWN

    def test_threshold_env_override(self, monkeypatch):
        monkeypatch.setenv(repogit.GRAPE_GIT_LARGE_REPO_BYTES_ENV, str(1024 ** 2))
        assert repogit.git_large_repo_threshold() == 1024 ** 2
        out = repogit.classify_fetch_timeout(
            repo_bytes=2 * 1024 ** 2, elapsed_sec=120)
        assert out["attribution"] == repogit.GIT_FETCH_TIMEOUT_LARGE_REPO

    def test_timeout_event_logs_repo_bytes_and_large_attribution(self, monkeypatch):
        captured = _capture_event_logs(monkeypatch)
        monkeypatch.setattr(repogit, "repo_base_scale",
                            lambda base: {"repo_bytes": 400 * 1024 ** 2})
        _timeout_fetch(monkeypatch)
        assert repogit.ensure_repo_base("gitcode:owner/repo", event_seq=96225) is None
        fail = [lg["data"] for _, logs in captured for lg in logs
                if lg["data"]["phase"] == "fail"]
        assert fail, captured
        assert fail[0]["error_code"] == repogit.GIT_FETCH_TIMEOUT
        assert fail[0]["repo_bytes"] == 400 * 1024 ** 2
        assert fail[0]["timeout_attribution"] == repogit.GIT_FETCH_TIMEOUT_LARGE_REPO
        assert "GRAPE_GIT_CLONE_TIMEOUT" in fail[0]["hint"]

    def test_timeout_event_logs_network_attribution(self, monkeypatch):
        captured = _capture_event_logs(monkeypatch)
        monkeypatch.setattr(repogit, "repo_base_scale",
                            lambda base: {"repo_bytes": 1 * 1024 ** 2})
        _timeout_fetch(monkeypatch)
        assert repogit.ensure_repo_base("gitcode:owner/repo", event_seq=96226) is None
        fail = [lg["data"] for _, logs in captured for lg in logs
                if lg["data"]["phase"] == "fail"]
        assert fail, captured
        assert fail[0]["error_code"] == repogit.GIT_FETCH_TIMEOUT
        assert fail[0]["timeout_attribution"] == repogit.GIT_FETCH_TIMEOUT_NETWORK