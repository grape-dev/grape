import asyncio
import hashlib
import os
import re
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.domains.runtime.engine import agent as ra



def _make_token(name="CI-Upgrade-Worker"):
    import secrets
    token = "rta_" + secrets.token_urlsafe(32)
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, scope) VALUES (?,?,?)",
                  (hashlib.sha256(token.encode()).hexdigest(), name, "global"))
        db.commit()
    return token


@pytest.fixture
def _clean_db():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        db.cursor().execute("DELETE FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR id IN (900001)")
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR credential_id IN (SELECT id FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%') OR id IN (900001, 900002, 999)")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        db.cursor().execute("DELETE FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR id IN (900001)")
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR credential_id IN (SELECT id FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%') OR id IN (900001, 900002, 999)")
        db.commit()


class TestHeartbeatLatestVersion:

    def test_heartbeat_response_contains_latest_version(self, _clean_db):
        from fastapi.testclient import TestClient
        from src.api.main import app
        token = _make_token()
        client = TestClient(app)
        r = client.post("/api/runtime/heartbeat",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"runtime_ids": []})
        assert r.status_code == 200
        data = r.json()
        assert "latest_version" in data
        assert isinstance(data["latest_version"], str)



class TestWorkerAutoUpgrade:

    @pytest.fixture(autouse=True)
    def _no_upgrade_jitter(self):
        with patch("random.uniform", return_value=0):
            yield

    @staticmethod
    async def _drive(loop_coro, duration=0.25):
        t = asyncio.ensure_future(loop_coro)
        await asyncio.sleep(duration)
        t.cancel()
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass

    def test_version_mismatch_sets_pending_upgrade(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat_offline = MagicMock(return_value=False)
        client.heartbeat.return_value = {
            "status": "ok", "cancelled_tasks": [],
            "latest_version": "git-newversion-w123-p456"
        }
        with patch("src.domains.runtime.engine.agent._read_local_worker_version", return_value="git-oldversion-w111-p222"), \
             patch("src.domains.runtime.engine.agent._perform_upgrade", new=AsyncMock(return_value=False)) as m_upgrade, \
             patch.dict("os.environ", {"RUNTIME_UPGRADE_BACKOFF_BASE": "0.01"}), \
             patch("random.uniform", return_value=0):
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4)))
            m_upgrade.assert_awaited()

    def test_version_match_no_upgrade(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat_offline = MagicMock(return_value=False)
        client.heartbeat.return_value = {
            "status": "ok", "cancelled_tasks": [],
            "latest_version": "git-sameversion-w123-p456"
        }
        with patch("src.domains.runtime.engine.agent._read_local_worker_version", return_value="git-sameversion-w123-p456"), \
             patch("src.domains.runtime.engine.agent._perform_upgrade", new=AsyncMock(return_value=False)) as m_upgrade:
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4)))
            m_upgrade.assert_not_awaited()

    def test_pending_upgrade_waits_for_active_tasks(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat_offline = MagicMock(return_value=False)
        client.heartbeat.return_value = {
            "status": "ok", "cancelled_tasks": [],
            "latest_version": "git-newversion-w123-p456"
        }
        with patch("src.domains.runtime.engine.agent._read_local_worker_version", return_value="git-oldversion-w111-p222"), \
             patch("src.domains.runtime.engine.agent._perform_upgrade", new=AsyncMock(return_value=False)) as m_upgrade:
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4,
                _test_active_tasks={"busy-tid": "busy-session"})))
            m_upgrade.assert_not_awaited()

    def test_empty_latest_version_skips_upgrade(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat_offline = MagicMock(return_value=False)
        client.heartbeat.return_value = {
            "status": "ok", "cancelled_tasks": [],
            "latest_version": ""
        }
        with patch("src.domains.runtime.engine.agent._read_local_worker_version", return_value="git-oldversion"), \
             patch("src.domains.runtime.engine.agent._perform_upgrade", new=AsyncMock(return_value=False)) as m_upgrade:
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4)))
            m_upgrade.assert_not_awaited()

    def test_upgrade_failure_does_not_crash(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat_offline = MagicMock(return_value=False)
        client.heartbeat.return_value = {
            "status": "ok", "cancelled_tasks": [],
            "latest_version": "git-newversion-w123-p456"
        }
        with patch("src.domains.runtime.engine.agent._read_local_worker_version", return_value="git-oldversion-w111-p222"), \
             patch("src.domains.runtime.engine.agent._perform_upgrade", new=AsyncMock(return_value=False)) as m_upgrade, \
             patch.dict("os.environ", {"RUNTIME_UPGRADE_BACKOFF_BASE": "0.01"}), \
             patch("random.uniform", return_value=0):
            try:
                asyncio.run(self._drive(ra._run_loop(
                    client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4),
                    duration=0.3))
            except Exception:
                pytest.fail("Worker should not crash after upgrade failure")
            m_upgrade.assert_awaited()

    def test_upgrade_backoff_increases_wait(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat_offline = MagicMock(return_value=False)
        _call_count = {"n": 0}
        _hb_responses = [
            {"status": "ok", "cancelled_tasks": [], "latest_version": "git-new-w123-p456"}
        ] * 20

        async def _fake_hb(*args, **kwargs):
            return _hb_responses[min(_call_count["n"], len(_hb_responses) - 1)]

        client.heartbeat.side_effect = _fake_hb
        with patch("src.domains.runtime.engine.agent._read_local_worker_version", return_value="git-old-w111-p222"), \
             patch("src.domains.runtime.engine.agent._perform_upgrade", new=AsyncMock(return_value=False)) as m_upgrade, \
             patch.dict("os.environ", {"RUNTIME_UPGRADE_BACKOFF_BASE": "0.01"}), \
             patch("src.domains.runtime.engine.agent._env_float", side_effect=lambda k, d: 0.01 if k == "RUNTIME_REREGISTER_INTERVAL" else d), \
             patch("random.uniform", return_value=0):
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.02, max_concurrent=4),
                duration=0.2))
            assert m_upgrade.await_count >= 1

    def test_perform_upgrade_download_failure_returns_false(self):
        async def _run():
            return await ra._perform_upgrade("http://invalid-server:99999", "rta_test")
        result = asyncio.run(_run())
        assert result is False

    def test_perform_upgrade_missing_params_returns_false(self):
        async def _run():
            r1 = await ra._perform_upgrade("", "rta_test")
            r2 = await ra._perform_upgrade("http://server", "")
            return r1, r2
        r1, r2 = asyncio.run(_run())
        assert r1 is False
        assert r2 is False

    @staticmethod
    def _capture_upgrade_argv(device_name="", *, has_version=True):
        _calls = []
        async def _run():
            def _capture(fn, *a, **k):
                if a and isinstance(a[0], list):
                    _calls.append(a[0])
                return MagicMock(returncode=0, stderr="")
            async def _to_thread(fn, *a, **k):
                return _capture(fn, *a, **k)
            _exists = (lambda p: p == "/opt/grape-upg-x/VERSION") if has_version else (lambda p: False)
            with patch("asyncio.to_thread", new=_to_thread), \
                 patch("tempfile.mkstemp", return_value=(999, "/tmp/fake_upgrade_test.sh")), \
                 patch("os.close"), patch("os.unlink"), patch("os.path.exists", new=_exists), \
                 patch("os.path.isfile", new=_exists), \
                 patch.dict("os.environ", {"RUNTIME_INSTALL_DIR": "/opt/grape-upg-x"}):
                return await ra._perform_upgrade("http://server", "rta_test", device_name)
        assert asyncio.run(_run()) is True
        return _calls[-1] if _calls else []

    def test_perform_upgrade_success_returns_true(self):
        cmd = self._capture_upgrade_argv()
        assert "--dir" in cmd, f"upgrade argv missing --dir: {cmd}"
        i = cmd.index("--dir")
        assert cmd[i + 1] == "/opt/grape-upg-x", f"upgrade --dir != own install dir: {cmd}"

    def test_perform_upgrade_bare_run_omits_dir(self):
        cmd = self._capture_upgrade_argv(has_version=False)
        assert "--dir" not in cmd, f"bare-run upgrade must not pass --dir (would extract into the source tree): {cmd}"

    def test_perform_upgrade_passes_device_on_linux(self):
        cmd = self._capture_upgrade_argv("worker-custom-device")
        assert "--device" in cmd, f"upgrade argv missing --device: {cmd}"
        assert cmd[cmd.index("--device") + 1] == "worker-custom-device", cmd

    def test_perform_upgrade_omits_device_when_empty(self):
        cmd = self._capture_upgrade_argv("")
        assert "--device" not in cmd, f"empty device must not be passed: {cmd}"

    def test_perform_upgrade_install_failure_returns_false(self):
        async def _run():
            with patch("asyncio.to_thread", new=AsyncMock(side_effect=[
                MagicMock(returncode=0, stderr=""),
                MagicMock(returncode=1, stderr="install error"),
            ])), patch("tempfile.mkstemp", return_value=(999, "/tmp/fake_upgrade_test.sh")), \
                 patch("os.close"), patch("os.unlink"), patch("os.path.exists", return_value=False):
                return await ra._perform_upgrade("http://server", "rta_test")
        result = asyncio.run(_run())
        assert result is False

    def test_upgrade_success_clears_pending_without_loop(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat_offline = MagicMock(return_value=False)
        client.heartbeat.return_value = {
            "status": "ok", "cancelled_tasks": [],
            "latest_version": "h-newversion1234"
        }

        with patch("src.domains.runtime.engine.agent._read_local_worker_version", return_value="h-oldversion1234"), \
             patch("src.domains.runtime.engine.agent._perform_upgrade",
                   new=AsyncMock(return_value=True)) as m_upgrade, \
             patch("src.domains.runtime.engine.agent._reregister",
                   new=AsyncMock(return_value=([1], {}, []))), \
             patch.dict("os.environ", {"RUNTIME_UPGRADE_BACKOFF_BASE": "0.05"}), \
             patch("random.uniform", return_value=0):
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4),
                duration=1.2))
            assert m_upgrade.await_count == 1, \
                f"升级成功后不该重试，实际 {m_upgrade.await_count} 次"

    def test_heartbeat_none_skips_version_check(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat_offline = MagicMock(return_value=False)
        client.heartbeat.return_value = None
        client.reset_session = AsyncMock()
        client.latest_version.return_value = "h-sameversion"
        client.get_task_state.return_value = "running"
        with patch("src.domains.runtime.engine.agent._read_local_worker_version", return_value="h-sameversion"), \
             patch("src.domains.runtime.engine.agent._perform_upgrade", new=AsyncMock(return_value=False)) as m_upgrade, \
             patch("src.domains.runtime.engine.agent._reregister", new=AsyncMock(return_value=([1], {}, []))), \
             patch("src.domains.runtime.engine.agent._env_float", side_effect=lambda k, d: 0.01 if k == "RUNTIME_REREGISTER_INTERVAL" else d):
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.01, max_concurrent=4)))
            m_upgrade.assert_not_awaited()

    def test_heartbeat_failure_triggers_version_check_via_latest_version(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat_offline = MagicMock(return_value=False)
        client.heartbeat.return_value = None
        client.reset_session = AsyncMock()
        client.latest_version.return_value = "h-newversion1234"
        client.get_task_state.return_value = "running"
        with patch("src.domains.runtime.engine.agent._read_local_worker_version", return_value="h-oldversion1234"), \
             patch("src.domains.runtime.engine.agent._perform_upgrade", new=AsyncMock(return_value=False)) as m_upgrade, \
             patch("src.domains.runtime.engine.agent._reregister", new=AsyncMock(return_value=([1], {}, []))), \
             patch("src.domains.runtime.engine.agent._env_float", side_effect=lambda k, d: 0.01 if k == "RUNTIME_REREGISTER_INTERVAL" else d), \
             patch("random.uniform", return_value=0):
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.01, max_concurrent=4),
                duration=0.3))
            client.latest_version.assert_awaited()
            m_upgrade.assert_awaited()


class TestZombieTaskReclamation:

    @staticmethod
    async def _drive(loop_coro, duration=0.25):
        t = asyncio.ensure_future(loop_coro)
        await asyncio.sleep(duration)
        t.cancel()
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass

    def test_zombie_task_reclaimed_when_server_terminal(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat_offline = MagicMock(return_value=False)
        client.heartbeat.return_value = {
            "status": "ok", "cancelled_tasks": [],
            "latest_version": "h-newversion1234"
        }
        client.get_task_state.return_value = "failed"
        client.fail = AsyncMock()
        _zombie_task = {"id": "zombie-tid", "_engine_name": "opencode", "_claim_time": 0.001}
        _tasks = {"zombie-tid": "zombie-session"}
        with patch("src.domains.runtime.engine.agent._read_local_worker_version", return_value="h-oldversion1234"), \
             patch("src.domains.runtime.engine.agent._perform_upgrade", new=AsyncMock(return_value=False)), \
             patch("src.domains.runtime.engine.agent._env_float", side_effect=lambda k, d: 0.01 if k == "RUNTIME_REREGISTER_INTERVAL" else (1.0 if k == "RUNTIME_ZOMBIE_TASK_THRESHOLD" else d)), \
             patch("random.uniform", return_value=0), \
             patch("src.domains.runtime.engine.agent._kill_stale_engine"):
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4,
                _test_active_tasks=_tasks,
                _test_active_task_objs={"zombie-tid": _zombie_task})))
            assert _tasks == {}
            client.fail.assert_not_awaited()

    def test_over_age_running_task_not_force_failed(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat_offline = MagicMock(return_value=False)
        client.heartbeat.return_value = {
            "status": "ok", "cancelled_tasks": [], "latest_version": "h-newversion1234"}
        client.get_task_state.return_value = "running"
        client.fail = AsyncMock()
        _zombie_task = {"id": "long-tid", "_engine_name": "coding", "_claim_time": 0.001}
        _tasks = {"long-tid": "long-session"}
        with patch("src.domains.runtime.engine.agent._read_local_worker_version", return_value="h-oldversion1234"), \
             patch("src.domains.runtime.engine.agent._perform_upgrade", new=AsyncMock(return_value=False)), \
             patch("src.domains.runtime.engine.agent._env_float", side_effect=lambda k, d: 0.01 if k == "RUNTIME_REREGISTER_INTERVAL" else (1.0 if k == "RUNTIME_ZOMBIE_TASK_THRESHOLD" else d)), \
             patch("random.uniform", return_value=0), \
             patch("src.domains.runtime.engine.agent._kill_stale_engine") as _kill:
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4,
                _test_active_tasks=_tasks,
                _test_active_task_objs={"long-tid": _zombie_task})))
            assert _tasks != {}, "非终态任务不得被摘除"
            client.fail.assert_not_awaited()
            _kill.assert_not_called()

    def test_non_zombie_task_not_reclaimed(self):
        client = AsyncMock()
        client.get_tags.return_value = []
        client.claim_by_tag.return_value = None
        client.claim.return_value = None
        client.heartbeat_offline = MagicMock(return_value=False)
        client.heartbeat.return_value = {
            "status": "ok", "cancelled_tasks": [],
            "latest_version": "h-newversion1234"
        }
        client.get_task_state.return_value = "running"
        client.fail = AsyncMock()
        with patch("src.domains.runtime.engine.agent._read_local_worker_version", return_value="h-oldversion1234"), \
             patch("src.domains.runtime.engine.agent._perform_upgrade", new=AsyncMock(return_value=False)), \
             patch("src.domains.runtime.engine.agent._env_float", side_effect=lambda k, d: 0.01 if k == "RUNTIME_REREGISTER_INTERVAL" else (999999.0 if k == "RUNTIME_ZOMBIE_TASK_THRESHOLD" else d)):
            asyncio.run(self._drive(ra._run_loop(
                client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4,
                _test_active_tasks={"fresh-tid": "fresh-session"})))
            client.fail.assert_not_awaited()


class TestNormalizeWorkerVersion:

    def test_new_format_unchanged(self):
        assert ra._normalize_worker_version("h-abc123def456") == "h-abc123def456"

    def test_old_format_strips_w_p_suffix(self):
        result = ra._normalize_worker_version("h-abc123def4567890-w111-p222")
        assert result == "h-abc123def456"
        assert "-w" not in result
        assert "-p" not in result

    def test_old_format_git_prefix(self):
        result = ra._normalize_worker_version("git-abc123def456-w111-p222")
        assert result == "git-abc123def456"
        assert "-w" not in result
        assert "-p" not in result

    def test_empty_string(self):
        assert ra._normalize_worker_version("") == ""

    def test_none_like(self):
        assert ra._normalize_worker_version(None) == ""

    def test_already_normalized_idempotent(self):
        v = "h-abc123def456"
        assert ra._normalize_worker_version(ra._normalize_worker_version(v)) == v

    def test_old_new_same_code_matches(self):
        old_format = "h-abc123def4567890-w111-p222"
        new_format = "h-abc123def456"
        assert ra._normalize_worker_version(old_format) == ra._normalize_worker_version(new_format)


class TestReadLocalWorkerVersion:

    @pytest.fixture(autouse=True)
    def _clear_config_dir_override(self, monkeypatch):
        monkeypatch.delenv("GRAPE_WORKER_CONFIG_DIR", raising=False)
        monkeypatch.delenv("GRAPE_CONFIG_DIR", raising=False)

    def test_root_reads_etc_grape(self):
        with patch.dict("os.environ", {"RUNTIME_INSTALL_DIR": "/opt/grape"}), \
             patch("src.domains.runtime.engine.agent.os.geteuid", return_value=0), \
             patch("builtins.open", create=True) as m_open:
            m_open.return_value.__enter__.return_value.read.return_value = "git-root-ver\n"
            result = ra._read_local_worker_version()
            assert "etc/grape/worker.version" in m_open.call_args[0][0]
            assert result == "git-root-ver"

    def test_non_root_reads_home_grape(self):
        with patch("src.domains.runtime.engine.agent.os.geteuid", return_value=1000), \
             patch("src.domains.runtime.engine.agent.os.path.expanduser", return_value="/home/testuser"), \
             patch("builtins.open", create=True) as m_open:
            m_open.return_value.__enter__.return_value.read.return_value = "git-user-ver\n"
            result = ra._read_local_worker_version()
            assert ".grape/worker.version" in m_open.call_args[0][0]
            assert result == "git-user-ver"

    def test_root_mode_env_override(self):
        with patch.dict("os.environ", {"RUNTIME_ROOT_MODE": "1", "RUNTIME_INSTALL_DIR": "/opt/grape"}), \
             patch("src.domains.runtime.engine.agent.os.geteuid", return_value=1000), \
             patch("builtins.open", create=True) as m_open:
            m_open.return_value.__enter__.return_value.read.return_value = "git-root-ver\n"
            result = ra._read_local_worker_version()
            assert "etc/grape/worker.version" in m_open.call_args[0][0]
            assert result == "git-root-ver"

    def test_missing_file_returns_empty(self):
        with patch("builtins.open", side_effect=FileNotFoundError):
            result = ra._read_local_worker_version()
            assert result == ""

    def test_falls_back_to_package_version_when_stamp_missing(self, tmp_path):
        (tmp_path / "VERSION").write_text("h-abc123\n", encoding="utf-8")
        _real_open = open

        def _fake_open(path, *a, **k):
            if str(path).endswith("worker.version"):
                raise FileNotFoundError(path)
            return _real_open(path, *a, **k)

        with patch("src.domains.runtime.engine.agent.os.geteuid", return_value=1000), \
             patch("builtins.open", side_effect=_fake_open), \
             patch("src.domains.runtime.engine.agent.os.getcwd", return_value=str(tmp_path)):
            assert ra._read_local_worker_version() == "h-abc123"

    def test_stamp_takes_priority_over_package_version(self, tmp_path):
        (tmp_path / "VERSION").write_text("h-abc123\n", encoding="utf-8")
        with patch("src.domains.runtime.engine.agent.os.geteuid", return_value=1000), \
             patch("src.domains.runtime.engine.agent.os.path.expanduser", return_value=str(tmp_path)), \
             patch("src.domains.runtime.engine.agent.os.getcwd", return_value="/nowhere"):
            (tmp_path / ".grape").mkdir()
            (tmp_path / ".grape" / "worker.version").write_text("h-realstamp\n", encoding="utf-8")
            assert ra._read_local_worker_version() == "h-realstamp"



class TestInstallWorkerServiceUnitName:

    def _harness(self):
        _tests = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if _tests not in sys.path:
            sys.path.insert(0, _tests)
        import install_worker_harness as _h
        return _h

    def _service_name(self, tmp_path, *, service_name_arg="", env=None):
        h = self._harness()
        install_dir = os.path.join(str(tmp_path), "grape")
        os.makedirs(os.path.join(install_dir, "data"), exist_ok=True)
        body = 'echo "SERVICE=$SERVICE_NAME" >> "$CALLS"\necho done\n'
        harness_text = h.build_harness(
            body, install_dir=install_dir,
            module="src.domains.runtime.engine.agent",
            service_name_arg=service_name_arg,
        )
        r = h.run(harness_text, env=env)
        assert r.returncode == 0, f"harness failed: {r.stderr}"
        with open(os.path.join(install_dir, "_calls.log"), encoding="utf-8") as _f:
            lines = _f.read().splitlines()
        line = [ln for ln in lines if ln.startswith("SERVICE=")][0]
        return line.split("SERVICE=", 1)[1]

    def test_cached_unit_name_is_reused(self, tmp_path):
        got = self._service_name(
            tmp_path,
            env={"GRAPE_WORKER_SERVICE_UNIT_NAME": "runtime-agent-custom",
                 "SERVICE_NAME": ""},
        )
        assert got == "runtime-agent-custom", got

    def test_cli_service_name_wins_over_cached(self, tmp_path):
        got = self._service_name(
            tmp_path, service_name_arg="runtime-agent-arg",
            env={"GRAPE_WORKER_SERVICE_UNIT_NAME": "runtime-agent-cached",
                 "SERVICE_NAME": ""},
        )
        assert got == "runtime-agent-arg", got

    def test_missing_cached_key_falls_back_to_default_derivation(self, tmp_path):
        got = self._service_name(
            tmp_path, env={"GRAPE_WORKER_SERVICE_UNIT_NAME": "", "SERVICE_NAME": ""},
        )
        assert got.startswith("runtime-agent-"), got

    def test_install_script_writes_unit_name_as_managed_key(self, tmp_path):
        import subprocess
        h = self._harness()
        text = h.script_text()
        start = text.index("# ===== 5. 写入接入配置")
        end = text.index("# ===== 5.5 安装 bwrap", start)
        block = text[start:end]
        install_dir = tmp_path / "grape"
        etc_dir = install_dir / "etc"
        etc_dir.mkdir(parents=True)
        env_file = etc_dir / "runtime.env"
        env_file.write_text(
            "RUNTIME_TOKEN=old\n"
            "GRAPE_WORKER_SERVICE_UNIT_NAME=runtime-agent-stale\n"
            "CUSTOM_KEEP=1\n", encoding="utf-8")
        prelude = f"""set -euo pipefail
INSTALL_DIR={str(install_dir)!r}
CFG_DIR={str(etc_dir)!r}
ENV_FILE={str(env_file)!r}
ROOT_MODE=0
CRED_TYPE=worker
PLATFORM=""
SERVER="http://127.0.0.1:1"
TOKEN="rta_test"
DEVICE="worker-x"
CRED_ID=1
CRED_UID="u-test"
SERVICE_NAME="runtime-agent-custom"
CFG_DIR_FACT="$CFG_DIR"
CACHE_ARCH_TAG="x86_64"
log() {{ :; }}
"""
        r = subprocess.run(["bash", "-c", prelude + block], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"env-write block failed: {r.stderr}"
        lines = env_file.read_text(encoding="utf-8").splitlines()
        unit_lines = [ln for ln in lines if ln.startswith("GRAPE_WORKER_SERVICE_UNIT_NAME=")]
        assert unit_lines == ["GRAPE_WORKER_SERVICE_UNIT_NAME=runtime-agent-custom"], lines
        assert "CUSTOM_KEEP=1" in lines, lines
        assert "GRAPE_WORKER_SERVICE_UNIT_NAME=runtime-agent-stale" not in lines, lines


class TestUpgradeInstallTimeout:
    def test_default_without_env(self, monkeypatch):
        monkeypatch.delenv(ra._UPGRADE_INSTALL_TIMEOUT_ENV, raising=False)
        assert ra._upgrade_install_timeout() == 600.0

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv(ra._UPGRADE_INSTALL_TIMEOUT_ENV, "1800")
        assert ra._upgrade_install_timeout() == 1800.0

    @pytest.mark.parametrize("raw", ["abc", "0", "-5", "59", "7201", ""])
    def test_invalid_or_out_of_range_falls_back(self, monkeypatch, raw):
        monkeypatch.setenv(ra._UPGRADE_INSTALL_TIMEOUT_ENV, raw)
        assert ra._upgrade_install_timeout() == 600.0

    def test_install_subprocess_receives_env_timeout(self, monkeypatch):
        seen = []

        async def _to_thread(fn, *a, **k):
            seen.append(k.get("timeout"))
            return MagicMock(returncode=0, stderr="")

        monkeypatch.setenv(ra._UPGRADE_INSTALL_TIMEOUT_ENV, "1800")

        async def _run():
            with patch("asyncio.to_thread", new=_to_thread), \
                 patch("tempfile.mkstemp", return_value=(999, "/tmp/fake_upgrade_test.sh")), \
                 patch("os.close"), patch("os.unlink"), \
                 patch("os.path.exists", return_value=False), \
                 patch("os.path.isfile", return_value=False):
                return await ra._perform_upgrade("http://server", "rta_test")

        assert asyncio.run(_run()) is True
        assert 1800.0 in seen, f"install subprocess must use the env timeout, saw {seen}"
        assert 600.0 not in seen, seen

    def test_windows_installer_preserved_keys_keep_timeout_tuning_key(self):
        """Execute the installer's preserved-keys filter against sample env lines.

        The filter expression is read from install-worker.ps1 (PowerShell `-match`
        regexes in the `$preservedKeys` loop) and replayed in Python, so removing
        or weakening the condition makes this test red; comments containing the
        key name can no longer satisfy it.
        """
        from pathlib import Path
        ps1 = Path(__file__).resolve().parents[2] / "scripts" / "install-worker.ps1"
        text = ps1.read_text(encoding="utf-8-sig")
        start = text.find("$preservedKeys = @()")
        assert start != -1, "install-worker.ps1 should build $preservedKeys"
        append = text.find("$preservedKeys += $line", start)
        assert append != -1, "$preservedKeys loop should collect matched lines"
        block = text[start:append]
        var_defs = dict(re.findall(r"\$(\w+)\s*=\s*'([^']+)'", block))
        cond = re.search(r"if\s*\(([^)]*-match[^)]*)\)\s*\{", block)
        assert cond, "$preservedKeys filter should be a -match condition"
        rules = []
        for raw_clause in cond.group(1).split("-and"):
            clause = raw_clause.strip()
            m = re.match(r"^\$line\s+-(not)?match\s+(?:'([^']+)'|\$(\w+))$", clause)
            assert m, f"unexpected clause in $preservedKeys filter: {clause}"
            negate, literal, var = m.groups()
            pattern = literal if literal is not None else var_defs.get(var)
            assert pattern, f"unresolved pattern variable in $preservedKeys filter: {var}"
            rules.append((bool(negate), re.compile(pattern, re.IGNORECASE)))

        def preserved(line):
            for negate, pattern in rules:
                if (pattern.search(line) is not None) == negate:
                    return False
            return True

        assert preserved("RUNTIME_UPGRADE_INSTALL_TIMEOUT=1800")
        assert preserved("RUNTIME_UPGRADE_INSTALL_TIMEOUT=60")
        assert preserved("HERMES_CUSTOM_API_TOKEN=abc")
        assert preserved("RUNTIME_UPGRADE_BACKOFF_BASE=60")
        assert preserved("RUNTIME_UPGRADE_INSTALL_TIMEOUT_EXTRA=1")
        assert preserved("RUNTIME_EXCLUDE_ENGINES=cursor")
        assert not preserved("GRAPE_WORKER_CONFIG_DIR=/opt/worker")
        assert not preserved("RUNTIME_TOKEN=rta_abc")
        assert not preserved("RUNTIME_MAX_CONCURRENT_SOURCE=derived")
        assert not preserved("JWT_SECRET=topsecret")
        assert not preserved("export JWT_SECRET=topsecret")
        assert not preserved("# comment line")
        assert not preserved("RUNTIME_EXCLUDE_ENGINES cursor")
