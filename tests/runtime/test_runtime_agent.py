
import asyncio

import io

import json

import sys

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.domains.runtime.engine import agent as ra

_is_win = sys.platform == "win32"

class TestCollectWorkerMetrics:

    def test_metrics_include_bandwidth_percent(self):
        with patch.object(ra.time, "sleep", return_value=None):
            metrics = ra._collect_worker_metrics()
        assert "bandwidth_percent" in metrics
        assert 0.0 <= metrics["bandwidth_percent"] <= 100.0

    def test_bandwidth_first_sample_zero(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_BANDWIDTH_THRESHOLD_MBPS", "1")
        if hasattr(ra._collect_worker_metrics, "_bw_prev"):
            del ra._collect_worker_metrics._bw_prev
        real_open = open

        def fake_open(path, *a, **k):
            if path == "/proc/net/dev":
                data = "Inter-|   Receive                                                |  Transmit\n" \
                       " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n" \
                       "  eth0: 500000 0 0 0 0 0 0 0 500000 0 0 0 0 0 0 0\n"
                return io.StringIO(data)
            return real_open(path, *a, **k)

        with patch("builtins.open", side_effect=fake_open):
            metrics = ra._collect_worker_metrics()
        assert metrics["bandwidth_percent"] == 0.0

    def test_bandwidth_diff_sampling(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_BANDWIDTH_THRESHOLD_MBPS", "1")
        if hasattr(ra._collect_worker_metrics, "_bw_prev"):
            del ra._collect_worker_metrics._bw_prev
        samples = iter([
            "Inter-|   Receive                                                |  Transmit\n" \
            " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n" \
            "  eth0: 500000 0 0 0 0 0 0 0 500000 0 0 0 0 0 0 0\n",
            "Inter-|   Receive                                                |  Transmit\n" \
            " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n" \
            "  eth0: 562500 0 0 0 0 0 0 0 562500 0 0 0 0 0 0 0\n",
        ])

        def fake_open(path, *a, **k):
            if path == "/proc/net/dev":
                return io.StringIO(next(samples))
            return real_open(path, *a, **k)

        real_open = open
        real_open = open
        with patch("builtins.open", side_effect=fake_open), \
                patch.object(ra.time, "time", side_effect=[1000.0, 1001.0]):
            ra._collect_worker_metrics()
            metrics = ra._collect_worker_metrics()
        assert metrics["bandwidth_percent"] == 100.0

class TestEnvHelpers:
    def test_env_float(self, monkeypatch):
        monkeypatch.setenv("X", "2.5")
        assert ra._env_float("X", 1) == 2.5
        assert ra._env_float("MISSING", 1.5) == 1.5

    def test_env_float_invalid_uses_default(self, monkeypatch):
        monkeypatch.setenv("X", "abc")
        assert ra._env_float("X", 3.0) == 3.0

    def test_env_int(self, monkeypatch):
        monkeypatch.setenv("X", "42")
        assert ra._env_int("X", 1) == 42
        assert ra._env_int("MISSING", 7) == 7

    def test_env_int_invalid_uses_default(self, monkeypatch):
        monkeypatch.setenv("X", "notnum")
        assert ra._env_int("X", 9) == 9

class TestRemapCwd:
    def test_no_mapping_default_home(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_CWD_PREFIX_MAP", raising=False)
        with patch("os.path.expanduser", return_value="/home/zhangsan"):
            assert ra._remap_cwd("/home/grape/org/repo") == "/home/zhangsan/org/repo"
        with patch("os.path.expanduser", return_value="/home/zhangsan"):
            assert ra._remap_cwd("/data/x") == "/data/x"

    def test_empty_path(self):
        assert ra._remap_cwd("") == ""

    def test_custom_mapping(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_CWD_PREFIX_MAP", "/home/grape=/home/lvjuntao,/opt/data=/data")
        assert ra._remap_cwd("/home/grape/a/b") == "/home/lvjuntao/a/b"
        assert ra._remap_cwd("/opt/data/c") == "/data/c"
        assert ra._remap_cwd("/elsewhere/x") == "/elsewhere/x"

class TestWorkerVersion:
    def test_reads_file(self):
        with patch("builtins.open", return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock(
                read=MagicMock(return_value="1.2.3\n"))))):
            assert ra._read_local_worker_version() == "1.2.3"

    def test_missing_file_returns_empty(self):
        with patch("builtins.open", side_effect=FileNotFoundError):
            assert ra._read_local_worker_version() == ""

class TestDiscoverLocalRuntimes:
    def test_success(self):
        with patch("src.domains.runtime.engine.registry.discover_runtimes", return_value=[
                {"name": "opencode", "cli_path": "/usr/bin/opencode", "installed": True}]):
            with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="opencode 1.0\n")):
                with patch.object(ra, "_validate_engine_model_registration",
                                  return_value={"engine": "opencode", "status": "skipped",
                                                "message": ""}):
                    out = ra._discover_local_runtimes()
        assert out[0]["name"] == "opencode"
        assert out[0]["healthy"] is True
        assert out[0]["version"] == "opencode 1.0"

    def test_unhealthy(self):
        with patch("src.domains.runtime.engine.registry.discover_runtimes", return_value=[
                {"name": "opencode", "cli_path": "/usr/bin/opencode", "installed": True}]):
            with patch("subprocess.run", side_effect=FileNotFoundError):
                out = ra._discover_local_runtimes()
        assert out[0]["healthy"] is False
        assert out[0]["version"] == ""

    def test_no_cli_path(self):
        with patch("src.domains.runtime.engine.registry.discover_runtimes", return_value=[
                {"name": "opencode", "cli_path": "", "installed": False}]):
            out = ra._discover_local_runtimes()
        assert out[0]["healthy"] is False

@pytest.mark.skipif(_is_win, reason="POSIX-only: pgrep/readlink/cwd")
class TestKillStaleEngine:
    def test_kills_matching_pid(self):
        task = {"cwd": "/home/grape/org/repo"}
        with patch("os.path.expanduser", return_value="/home/zhangsan"), \
             patch("subprocess.run", return_value=MagicMock(stdout="1234\n")) as m_run, \
             patch("os.readlink", return_value="/home/zhangsan/org/repo/x"), \
             patch("src.domains.runtime.engine.os_adapter.terminate_process_tree",
                   return_value={"killed": [1234], "escaped": [], "failed": [],
                                 "escalated": False}) as m_term:
            ra._kill_stale_engine(task)
        assert m_term.call_args.args[0] == 1234
        assert m_term.call_args.kwargs.get("workspace")
        pgrep_cmd = m_run.call_args_list[0][0][0]
        assert pgrep_cmd[:4] == ["pgrep", "-u", ra._current_username(), "-f"]

    def test_no_processes(self):
        with patch("subprocess.run", return_value=MagicMock(stdout="")), \
             patch("os.readlink", side_effect=FileNotFoundError), \
             patch("src.domains.runtime.engine.os_adapter.terminate_process_tree") as m_term:
            ra._kill_stale_engine({})
        m_term.assert_not_called()

class TestRegisterNoEngines:

    def test_register_failed_empty_ids_no_engines(self):
        assert ra._register_failed([], []) is False

    def test_register_failed_empty_ids_with_engines(self):
        assert ra._register_failed([], [{"name": "opencode", "installed": True}]) is True

    def test_register_failed_with_ids(self):
        assert ra._register_failed([1], []) is False
        assert ra._register_failed([1], [{"name": "opencode", "installed": True}]) is False

class TestReregister:
    def _client(self, ids):
        c = AsyncMock()
        c.register.return_value = ids
        return c

    def test_success_recovers_orphans(self):
        c = MagicMock()
        c.register = AsyncMock(return_value=([1, 2], "https://p/probe"))
        c.recover_orphans = AsyncMock()
        c.reset_session = AsyncMock()
        with patch.object(ra, "_discover_local_runtimes",
                          return_value=[{"name": "opencode", "installed": True, "cli_path": "/bin/oc"}]):
            result = asyncio.run(ra._reregister(c, [], "dev", recover_orphans=True))
        assert result is not None
        ids, engine_by_rid, installed = result
        assert ids == [1, 2]
        assert installed and installed[0]["name"] == "opencode"
        assert c.recover_orphans.await_count == 2

    def test_defaults_to_no_recovery(self):
        c = MagicMock()
        c.register = AsyncMock(return_value=([1, 2], "https://p/probe"))
        c.recover_orphans = AsyncMock()
        c.reset_session = AsyncMock()
        with patch.object(ra, "_discover_local_runtimes",
                          return_value=[{"name": "opencode", "installed": True, "cli_path": "/bin/oc"}]):
            result = asyncio.run(ra._reregister(c, [], "dev"))
        assert result is not None
        assert result[0] == [1, 2]
        assert c.recover_orphans.await_count == 0

    def test_empty_ids_no_engines_is_success(self):
        c = MagicMock()
        c.register = AsyncMock(return_value=([], ""))
        c.reset_session = AsyncMock()
        with patch.object(ra, "_discover_local_runtimes", return_value=[]):
            result = asyncio.run(ra._reregister(c, [], "dev"))
        assert result == ([], {}, [])

    def test_empty_ids_with_engines_returns_none(self):
        c = MagicMock()
        c.register = AsyncMock(return_value=([], ""))
        c.reset_session = AsyncMock()
        with patch.object(ra, "_discover_local_runtimes",
                          return_value=[{"name": "opencode", "installed": True, "cli_path": "/bin/oc"}]):
            assert asyncio.run(ra._reregister(c, [], "dev")) is None

    def test_register_exception_returns_none(self):
        c = MagicMock()
        c.register = AsyncMock(side_effect=RuntimeError("boom"))
        c.reset_session = AsyncMock()
        with patch.object(ra, "_discover_local_runtimes", return_value=[]):
            assert asyncio.run(ra._reregister(c, [], "dev")) is None

    def test_rediscovers_newly_installed_engines(self):
        c = MagicMock()
        c.register = AsyncMock(return_value=([7], ""))
        c.recover_orphans = AsyncMock()
        c.reset_session = AsyncMock()
        new_engine = {"name": "hermes", "installed": True, "cli_path": "/bin/hermes"}
        with patch.object(ra, "_discover_local_runtimes", return_value=[new_engine]):
            result = asyncio.run(ra._reregister(c, [], "dev"))
        assert result is not None
        ids, engine_by_rid, installed = result
        assert ids == [7]
        assert installed == [new_engine]
        sent = c.register.await_args.args[0]
        assert sent and sent[0]["name"] == "hermes"

class TestStreamRuntimeAsync:
    async def _collect(self, agen):
        return [evt async for evt in agen]

    def test_bridges_events_from_producer(self):
        with patch("src.domains.runtime.engine.executor.stream_runtime",
                   return_value=iter([("step_start", "s"), ("text", "hi"), ("done", {"exit_code": 0})])):
            events = asyncio.run(self._collect(ra._stream_runtime_async("prompt", "/w")))
        assert events == [("step_start", "s"), ("text", "hi"), ("done", {"exit_code": 0})]

    def test_producer_error_ends_generator(self):
        def _boom(*a, **k):
            raise RuntimeError("opencode crashed")

        with patch("src.domains.runtime.engine.executor.stream_runtime", side_effect=_boom):
            events = asyncio.run(self._collect(ra._stream_runtime_async("prompt", "/w")))
        assert events == []

class TestExecuteTaskTokenInjection:

    def _chat_task(self, **kw):
        t = {
            "id": "task-chat-1", "agent_type": "chat", "event_type": "chat",
            "user_id": 7, "repo_key": "songspace/shelltest", "issue_id": "58",
            "prompt": "hello", "cwd": "/tmp/cg-token-test",
            "runtime_session_id": "", "env_extra": "{}",
            "skill_files": "{}", "project_info_files": "{}", "knowledge_files": "{}",
            "repo_gitcode_token": "BOT_REPO_TOKEN",
        }
        t.update(kw)
        return t

    def _fake_stream(self):
        holder = {"last_kwargs": None}

        async def gen(*args, **kwargs):
            holder["last_kwargs"] = kwargs
            yield "text", {"text": "hi", "type": "text"}
            yield "done", {"text": "ok", "exit_code": 0, "oc_session_id": "ses_x"}
        return gen, holder

    async def _run(self, task):
        client = AsyncMock()
        fake, holder = self._fake_stream()
        with patch("src.domains.runtime.engine.agent._stream_runtime_async", new=fake), \
             patch("src.api.deps.get_user_token_for_repo", return_value="USER_TOKEN_ABC") as m_ut, \
             patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id", return_value={"username": "testuser", "id": 7}):
            await ra._execute_task(client, task, "hermes-worker-1")
        return holder["last_kwargs"], m_ut

    def test_chat_task_injects_user_token(self):
        kwargs, m_ut = asyncio.run(self._run(self._chat_task()))
        assert kwargs["user_token"] == "USER_TOKEN_ABC"
        assert kwargs["bot_token"] == "BOT_REPO_TOKEN"
        m_ut.assert_called_once()

    def test_non_chat_task_no_user_token(self):
        t = self._chat_task(agent_type="coding", event_type="issue")
        kwargs, m_ut = asyncio.run(self._run(t))
        assert kwargs["user_token"] == ""
        assert kwargs["bot_token"] == "BOT_REPO_TOKEN"

class TestRunLoop:

    @staticmethod
    async def _drive(loop_coro, duration=0.25):
        t = asyncio.ensure_future(loop_coro)
        await asyncio.sleep(duration)
        t.cancel()
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass

    def test_periodic_reregister(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_REREGISTER_INTERVAL", "0.01")
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat.return_value = {"status": "ok", "cancelled_tasks": []}
        with patch("src.domains.runtime.engine.agent._reregister", new=AsyncMock(return_value=([1], {}, []))) as m_rr:
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4)))
        m_rr.assert_awaited()
        assert m_rr.await_args.kwargs.get("recover_orphans") is False

    def test_claims_and_executes(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = {"task": {"id": "t1", "issue_session_id": "s1", "agent_session_id": "a1"}, "scan_request": False}
        client.heartbeat.return_value = {"status": "ok", "cancelled_tasks": []}
        exec_mock = AsyncMock()
        asyncio.run(self._drive(ra._run_loop(
            client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4,
            _test_execute=exec_mock)))
        exec_mock.assert_awaited()
        assert client.claim.await_count > 0

    def test_session_conflict_requeues(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = {"task": {"id": "t1", "issue_session_id": "s_busy"}, "scan_request": False}
        client.heartbeat.return_value = {"status": "ok", "cancelled_tasks": []}
        exec_mock = AsyncMock()
        asyncio.run(self._drive(ra._run_loop(
            client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4,
            _test_execute=exec_mock, _test_active={"s_busy"})))
        client.requeue.assert_awaited()
        exec_mock.assert_not_awaited()

    def test_max_concurrent_skips(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = {"task": {"id": "t1", "issue_session_id": "s2"}, "scan_request": False}
        client.heartbeat.return_value = {"status": "ok", "cancelled_tasks": []}
        exec_mock = AsyncMock()
        asyncio.run(self._drive(ra._run_loop(
            client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=1,
            _test_execute=exec_mock, _test_active={"occupied"})))
        exec_mock.assert_not_awaited()
        client.requeue.assert_not_awaited()

    def test_heartbeat_failure_triggers_reregister(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat.return_value = None
        client.reset_session = AsyncMock()
        with patch("src.domains.runtime.engine.agent._reregister", new=AsyncMock(return_value=([1], {}, []))):
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.01, max_concurrent=4)))
        client.reset_session.assert_awaited()
        assert client.reset_session.await_count >= 3

    def test_claim_exception_counts_heartbeat_failure(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.side_effect = RuntimeError("net")
        client.heartbeat.return_value = {"status": "ok", "cancelled_tasks": []}
        exec_mock = AsyncMock()
        asyncio.run(self._drive(ra._run_loop(
            client, [1], poll_interval=0.01, heartbeat_interval=0.01, max_concurrent=4,
            _test_execute=exec_mock)))
        exec_mock.assert_not_awaited()

"""RuntimeAgent 边端单元测试（src/domains/runtime/engine/agent.py）。

覆盖：env 解析、cwd 路径映射、本机 CLI 发现、超时杀进程、worker 版本读取、
重注册、主循环（claim 去重 / D9 串行冲突 / 并发上限 / 心跳失败自动重注册）。
"""
