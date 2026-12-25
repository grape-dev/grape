
import asyncio

import inspect

import json

import time

import pytest

from unittest.mock import patch, MagicMock, AsyncMock

def _fake_db(rows):
    db = MagicMock()
    cur = MagicMock()
    cur.fetchall.side_effect = [rows, []]
    db.cursor.return_value = cur
    return db

class TestVerifyBotToken:

    def test_gitcode_healthy(self):
        _prov = _mock_provider(verify_ok=True)
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for", return_value="valid_gc_token"), \
             patch("src.domains.mgmt.vcs.create_provider", return_value=_prov):
            from src.domains.runtime.engine.bot_token_health import _verify_bot_token
            result = _verify_bot_token("gitcode")
        assert result["healthy"] is True
        assert result["error_type"] == ""

    def test_github_healthy(self):
        _prov = _mock_provider(verify_ok=True)
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for", return_value="valid_gh_token"), \
             patch("src.domains.mgmt.vcs.create_provider", return_value=_prov):
            from src.domains.runtime.engine.bot_token_health import _verify_bot_token
            result = _verify_bot_token("github")
        assert result["healthy"] is True
        assert result["error_type"] == ""

    def test_gitcode_401(self):
        _prov = _mock_provider(verify_ok=False, err=RuntimeError("failed (401): Unauthorized"))
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for", return_value="bad_token"), \
             patch("src.domains.mgmt.vcs.create_provider", return_value=_prov):
            from src.domains.runtime.engine.bot_token_health import _verify_bot_token
            result = _verify_bot_token("gitcode")
        assert result["healthy"] is False
        assert result["error_type"] == "auth"

    def test_github_401(self):
        _prov = _mock_provider(verify_ok=False, err=RuntimeError("failed (401): Bad credentials"))
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for", return_value="bad_gh_token"), \
             patch("src.domains.mgmt.vcs.create_provider", return_value=_prov):
            from src.domains.runtime.engine.bot_token_health import _verify_bot_token
            result = _verify_bot_token("github")
        assert result["healthy"] is False
        assert result["error_type"] == "auth"

    def test_gitcode_network_error(self):
        _prov = _mock_provider(verify_ok=False, err=RuntimeError("Cannot reach GitCode API: timeout"))
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for", return_value="valid_token"), \
             patch("src.domains.mgmt.vcs.create_provider", return_value=_prov):
            from src.domains.runtime.engine.bot_token_health import _verify_bot_token
            result = _verify_bot_token("gitcode")
        assert result["healthy"] is False
        assert result["error_type"] == "network"

    def test_github_network_error(self):
        _prov = _mock_provider(verify_ok=False, err=RuntimeError("Cannot reach GitHub API: timeout"))
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for", return_value="valid_gh_token"), \
             patch("src.domains.mgmt.vcs.create_provider", return_value=_prov):
            from src.domains.runtime.engine.bot_token_health import _verify_bot_token
            result = _verify_bot_token("github")
        assert result["healthy"] is False
        assert result["error_type"] == "network"

    def test_gitcode_not_configured(self):
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for", return_value=""):
            from src.domains.runtime.engine.bot_token_health import _verify_bot_token
            result = _verify_bot_token("gitcode")
        assert result["healthy"] is False
        assert result["error_type"] == "config"
        assert "GitCode" in result["error"]

    def test_github_not_configured(self):
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for", return_value=""):
            from src.domains.runtime.engine.bot_token_health import _verify_bot_token
            result = _verify_bot_token("github")
        assert result["healthy"] is False
        assert result["error_type"] == "config"
        assert "GitHub" in result["error"]

class TestVerifyGlobalBotToken:

    def test_both_healthy(self):
        with patch("src.domains.runtime.engine.bot_token_health._verify_bot_token") as mock_verify:
            mock_verify.side_effect = lambda p: {"healthy": True, "error": "", "error_type": ""}
            from src.domains.runtime.engine.bot_token_health import _verify_global_bot_token
            result = _verify_global_bot_token()
        assert "platforms" in result
        assert result["platforms"]["gitcode"]["healthy"] is True
        assert result["platforms"]["github"]["healthy"] is True

    def test_one_fails(self):
        def mock_verify(provider):
            if provider == "gitcode":
                return {"healthy": True, "error": "", "error_type": ""}
            return {"healthy": False, "error": "401", "error_type": "auth"}
        with patch("src.domains.runtime.engine.bot_token_health._verify_bot_token", side_effect=mock_verify):
            from src.domains.runtime.engine.bot_token_health import _verify_global_bot_token
            result = _verify_global_bot_token()
        assert result["platforms"]["gitcode"]["healthy"] is True
        assert result["platforms"]["github"]["healthy"] is False
        assert result["platforms"]["github"]["error_type"] == "auth"

    def test_both_fail(self):
        def mock_verify(provider):
            if provider == "gitcode":
                return {"healthy": False, "error": "timeout", "error_type": "network"}
            return {"healthy": False, "error": "401", "error_type": "auth"}
        with patch("src.domains.runtime.engine.bot_token_health._verify_bot_token", side_effect=mock_verify):
            from src.domains.runtime.engine.bot_token_health import _verify_global_bot_token
            result = _verify_global_bot_token()
        assert result["platforms"]["gitcode"]["error_type"] == "network"
        assert result["platforms"]["github"]["error_type"] == "auth"

    def test_one_config(self):
        def mock_verify(provider):
            if provider == "gitcode":
                return {"healthy": True, "error": "", "error_type": ""}
            return {"healthy": False, "error": "GitHub token not configured", "error_type": "config"}
        with patch("src.domains.runtime.engine.bot_token_health._verify_bot_token", side_effect=mock_verify):
            from src.domains.runtime.engine.bot_token_health import _verify_global_bot_token
            result = _verify_global_bot_token()
        assert result["platforms"]["gitcode"]["healthy"] is True
        assert result["platforms"]["github"]["error_type"] == "config"

class TestUpdateHealthStatus:

    def test_first_check_both_healthy(self):
        result = {"platforms": {
            "gitcode": {"healthy": True, "error": "", "error_type": ""},
            "github": {"healthy": True, "error": "", "error_type": ""},
        }}
        with patch("src.domains.runtime.engine.bot_token_health._get_health_status", return_value=None), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.domains.runtime.engine.bot_token_health import _update_health_status
            _update_health_status(result)
            status = json.loads(mock_set.call_args[0][1])
        assert status["overall"] == "healthy"
        assert status["platforms"]["gitcode"]["consecutive_failures"] == 0
        assert status["platforms"]["github"]["consecutive_failures"] == 0

    def test_first_failure_unhealthy(self):
        result = {"platforms": {
            "gitcode": {"healthy": True, "error": "", "error_type": ""},
            "github": {"healthy": False, "error": "401", "error_type": "auth"},
        }}
        with patch("src.domains.runtime.engine.bot_token_health._get_health_status", return_value=None), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.domains.runtime.engine.bot_token_health import _update_health_status
            _update_health_status(result)
            status = json.loads(mock_set.call_args[0][1])
        assert status["overall"] == "degraded"
        assert status["platforms"]["github"]["consecutive_failures"] == 1
        assert status["platforms"]["github"]["unhealthy"] is True
        assert status["platforms"]["github"]["degraded"] is False
        assert status["platforms"]["gitcode"]["healthy"] is True

    def test_third_failure_unhealthy(self):
        prev = {"overall": "degraded", "platforms": {
            "gitcode": {"healthy": True, "consecutive_failures": 0, "degraded": False, "unhealthy": False,
                        "error_type": "", "error": ""},
            "github": {"healthy": False, "consecutive_failures": 2, "degraded": True, "unhealthy": False,
                       "error_type": "auth", "error": "401"},
        }}
        result = {"platforms": {
            "gitcode": {"healthy": False, "error": "timeout", "error_type": "network"},
            "github": {"healthy": False, "error": "401", "error_type": "auth"},
        }}
        with patch("src.domains.runtime.engine.bot_token_health._get_health_status", return_value=prev), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.domains.runtime.engine.bot_token_health import _update_health_status
            _update_health_status(result)
            status = json.loads(mock_set.call_args[0][1])
        assert status["platforms"]["github"]["consecutive_failures"] == 3
        assert status["platforms"]["github"]["unhealthy"] is True
        assert status["overall"] == "degraded"

    def test_both_platforms_unhealthy(self):
        prev = {"overall": "degraded", "platforms": {
            "gitcode": {"healthy": False, "consecutive_failures": 2, "degraded": False, "unhealthy": True,
                        "error_type": "auth", "error": "401"},
            "github": {"healthy": False, "consecutive_failures": 2, "degraded": False, "unhealthy": True,
                       "error_type": "auth", "error": "401"},
        }}
        result = {"platforms": {
            "gitcode": {"healthy": False, "error": "401", "error_type": "auth"},
            "github": {"healthy": False, "error": "401", "error_type": "auth"},
        }}
        with patch("src.domains.runtime.engine.bot_token_health._get_health_status", return_value=prev), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.domains.runtime.engine.bot_token_health import _update_health_status
            _update_health_status(result)
            status = json.loads(mock_set.call_args[0][1])
        assert status["platforms"]["gitcode"]["consecutive_failures"] == 3
        assert status["platforms"]["gitcode"]["unhealthy"] is True
        assert status["platforms"]["github"]["consecutive_failures"] == 3
        assert status["platforms"]["github"]["unhealthy"] is True
        assert status["overall"] == "unhealthy"

    def test_one_platform_unhealthy_other_healthy(self):
        prev = {"overall": "degraded", "platforms": {
            "gitcode": {"healthy": True, "consecutive_failures": 0, "degraded": False, "unhealthy": False,
                        "error_type": "", "error": ""},
            "github": {"healthy": False, "consecutive_failures": 2, "degraded": True, "unhealthy": False,
                       "error_type": "auth", "error": "401"},
        }}
        result = {"platforms": {
            "gitcode": {"healthy": True, "error": "", "error_type": ""},
            "github": {"healthy": False, "error": "401", "error_type": "auth"},
        }}
        with patch("src.domains.runtime.engine.bot_token_health._get_health_status", return_value=prev), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.domains.runtime.engine.bot_token_health import _update_health_status
            _update_health_status(result)
            status = json.loads(mock_set.call_args[0][1])
        assert status["platforms"]["github"]["consecutive_failures"] == 3
        assert status["platforms"]["github"]["unhealthy"] is True
        assert status["platforms"]["gitcode"]["healthy"] is True
        assert status["overall"] == "degraded"

    def test_recovery_resets_counter(self):
        prev = {"overall": "degraded", "platforms": {
            "gitcode": {"healthy": False, "consecutive_failures": 2, "degraded": True, "unhealthy": False,
                        "error_type": "auth", "error": "401"},
        }}
        result = {"platforms": {
            "gitcode": {"healthy": True, "error": "", "error_type": ""},
            "github": {"healthy": True, "error": "", "error_type": ""},
        }}
        with patch("src.domains.runtime.engine.bot_token_health._get_health_status", return_value=prev), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.domains.runtime.engine.bot_token_health import _update_health_status
            _update_health_status(result)
            status = json.loads(mock_set.call_args[0][1])
        assert status["overall"] == "healthy"
        assert status["platforms"]["gitcode"]["consecutive_failures"] == 0

    def test_config_platform_skipped(self):
        result = {"platforms": {
            "gitcode": {"healthy": True, "error": "", "error_type": ""},
            "github": {"healthy": False, "error": "GitHub token not configured", "error_type": "config"},
        }}
        with patch("src.domains.runtime.engine.bot_token_health._get_health_status", return_value=None), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.domains.runtime.engine.bot_token_health import _update_health_status
            _update_health_status(result)
            status = json.loads(mock_set.call_args[0][1])
        assert "github" not in status["platforms"]
        assert status["platforms"]["gitcode"]["healthy"] is True
        assert status["overall"] == "healthy"

    def test_config_platform_skipped_other_fails(self):
        result = {"platforms": {
            "gitcode": {"healthy": False, "error": "401", "error_type": "auth"},
            "github": {"healthy": False, "error": "GitHub token not configured", "error_type": "config"},
        }}
        with patch("src.domains.runtime.engine.bot_token_health._get_health_status", return_value=None), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.domains.runtime.engine.bot_token_health import _update_health_status
            _update_health_status(result)
            status = json.loads(mock_set.call_args[0][1])
        assert "github" not in status["platforms"]
        assert status["platforms"]["gitcode"]["consecutive_failures"] == 1
        assert status["overall"] == "unhealthy"

    def test_config_platform_skipped_other_reaches_unhealthy(self):
        prev = {"overall": "degraded", "platforms": {
            "gitcode": {"healthy": False, "consecutive_failures": 2, "degraded": True, "unhealthy": False,
                        "error_type": "auth", "error": "401"},
        }}
        result = {"platforms": {
            "gitcode": {"healthy": False, "error": "401", "error_type": "auth"},
            "github": {"healthy": False, "error": "GitHub token not configured", "error_type": "config"},
        }}
        with patch("src.domains.runtime.engine.bot_token_health._get_health_status", return_value=prev), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.domains.runtime.engine.bot_token_health import _update_health_status
            _update_health_status(result)
            status = json.loads(mock_set.call_args[0][1])
        assert "github" not in status["platforms"]
        assert status["platforms"]["gitcode"]["consecutive_failures"] == 3
        assert status["platforms"]["gitcode"]["unhealthy"] is True
        assert status["overall"] == "unhealthy"

    def test_both_config_skipped(self):
        result = {"platforms": {
            "gitcode": {"healthy": False, "error": "GitCode token not configured", "error_type": "config"},
            "github": {"healthy": False, "error": "GitHub token not configured", "error_type": "config"},
        }}
        with patch("src.domains.runtime.engine.bot_token_health._get_health_status", return_value=None), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.domains.runtime.engine.bot_token_health import _update_health_status
            _update_health_status(result)
            status = json.loads(mock_set.call_args[0][1])
        assert status["platforms"] == {}
        assert status["overall"] == "healthy"

    def test_independent_failure_counters(self):
        prev = {"overall": "unhealthy", "platforms": {
            "gitcode": {"healthy": False, "consecutive_failures": 1, "degraded": False, "unhealthy": True,
                        "error_type": "auth", "error": "401"},
            "github": {"healthy": True, "consecutive_failures": 0, "degraded": False, "unhealthy": False,
                       "error_type": "", "error": ""},
        }}
        result = {"platforms": {
            "gitcode": {"healthy": False, "error": "401", "error_type": "auth"},
            "github": {"healthy": False, "error": "401", "error_type": "auth"},
        }}
        with patch("src.domains.runtime.engine.bot_token_health._get_health_status", return_value=prev), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.domains.runtime.engine.bot_token_health import _update_health_status
            _update_health_status(result)
            status = json.loads(mock_set.call_args[0][1])
        assert status["platforms"]["gitcode"]["consecutive_failures"] == 2
        assert status["platforms"]["github"]["consecutive_failures"] == 1
        assert status["platforms"]["gitcode"]["unhealthy"] is True
        assert status["platforms"]["github"]["unhealthy"] is True
        assert status["overall"] == "unhealthy"

    def test_mixed_error_types_per_platform(self):
        result = {"platforms": {
            "gitcode": {"healthy": False, "error": "timeout", "error_type": "network"},
            "github": {"healthy": False, "error": "401", "error_type": "auth"},
        }}
        with patch("src.domains.runtime.engine.bot_token_health._get_health_status", return_value=None), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.domains.runtime.engine.bot_token_health import _update_health_status
            _update_health_status(result)
            status = json.loads(mock_set.call_args[0][1])
        assert status["platforms"]["gitcode"]["error_type"] == "network"
        assert status["platforms"]["github"]["error_type"] == "auth"

class TestVerifyRepoBotTokensAsync:

    REPOS = [(f"gitcode:org/repo{i}", "gitcode") for i in range(25)]

    @pytest.mark.asyncio
    async def test_started_log_with_repo_count(self, caplog):
        import logging
        from src.domains.runtime.engine import bot_token_health as bth
        verify_mock = MagicMock()
        with caplog.at_level(logging.INFO, logger="devops-bot"), \
             patch("src.kernel.session_manager.db", _fake_db([(r[0],) for r in self.REPOS])), \
             patch("src.kernel.session_manager.db_lock", MagicMock()), \
             patch("src.domains.runtime.engine.bot_token_health._verify_single_repo_token", verify_mock):
            await bth._verify_repo_bot_tokens()
        assert any("started" in rec.message and "25" in rec.message for rec in caplog.records)

    @pytest.mark.asyncio
    async def test_covers_all_repos_in_batches(self):
        from src.domains.runtime.engine import bot_token_health as bth
        verify_mock = MagicMock()
        with patch("src.kernel.session_manager.db", _fake_db([(r[0],) for r in self.REPOS])), \
             patch("src.kernel.session_manager.db_lock", MagicMock()), \
             patch("src.domains.runtime.engine.bot_token_health._verify_single_repo_token", verify_mock), \
             patch("src.domains.runtime.engine.bot_token_health.REPO_BATCH_INTERVAL", 0):
            await bth._verify_repo_bot_tokens()
        assert verify_mock.call_count == 25
        called = {c.args[0] for c in verify_mock.call_args_list}
        assert called == {r[0] for r in self.REPOS}

    @pytest.mark.asyncio
    async def test_batch_interval_uses_asyncio_sleep(self):
        from src.domains.runtime.engine import bot_token_health as bth
        verify_mock = MagicMock()
        sleeps = []

        async def _track_sleep(s):
            sleeps.append(s)

        with patch("src.kernel.session_manager.db", _fake_db([(r[0],) for r in self.REPOS])), \
             patch("src.kernel.session_manager.db_lock", MagicMock()), \
             patch("src.domains.runtime.engine.bot_token_health._verify_single_repo_token", verify_mock), \
             patch("src.domains.runtime.engine.bot_token_health.REPO_BATCH_INTERVAL", 0.01), \
             patch("asyncio.sleep", side_effect=_track_sleep), \
             patch("time.sleep") as mock_time_sleep:
            await bth._verify_repo_bot_tokens()
        assert len(sleeps) == 2
        assert sleeps == [0.01, 0.01]
        mock_time_sleep.assert_not_called()

    @pytest.mark.asyncio
    async def test_batch_concurrency(self):
        from src.domains.runtime.engine import bot_token_health as bth
        import threading
        lock = threading.Lock()
        state = {"active": 0, "max_active": 0}

        def slow_verify(repo_key, provider):
            with lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            time.sleep(0.05)
            with lock:
                state["active"] -= 1

        t0 = time.monotonic()
        with patch("src.kernel.session_manager.db", _fake_db([(r[0],) for r in self.REPOS])), \
             patch("src.kernel.session_manager.db_lock", MagicMock()), \
             patch("src.domains.runtime.engine.bot_token_health._verify_single_repo_token", side_effect=slow_verify), \
             patch("src.domains.runtime.engine.bot_token_health.REPO_BATCH_INTERVAL", 0):
            await bth._verify_repo_bot_tokens()
        elapsed = time.monotonic() - t0
        assert state["max_active"] > 1
        assert elapsed < 0.6

    @pytest.mark.asyncio
    async def test_event_loop_not_blocked(self):
        from src.domains.runtime.engine import bot_token_health as bth

        def slow_verify(repo_key, provider):
            time.sleep(0.05)

        heartbeat_done = []

        async def heartbeat():
            for _ in range(20):
                await asyncio.sleep(0.02)
                heartbeat_done.append(time.monotonic())

        hb = asyncio.create_task(heartbeat())
        with patch("src.kernel.session_manager.db", _fake_db([(r[0],) for r in self.REPOS])), \
             patch("src.kernel.session_manager.db_lock", MagicMock()), \
             patch("src.domains.runtime.engine.bot_token_health._verify_single_repo_token", side_effect=slow_verify), \
             patch("src.domains.runtime.engine.bot_token_health.REPO_BATCH_INTERVAL", 0):
            await bth._verify_repo_bot_tokens()
        await hb
        gaps = [b - a for a, b in zip(heartbeat_done, heartbeat_done[1:])]
        assert max(gaps) < 0.5

    @pytest.mark.asyncio
    async def test_no_time_sleep_in_function(self):
        from src.domains.runtime.engine import bot_token_health as bth
        src = inspect.getsource(bth._verify_repo_bot_tokens)
        assert "time.sleep" not in src
        assert "asyncio.sleep" in src

    @pytest.mark.asyncio
    async def test_loop_awaits_repo_check(self):
        from src.domains.runtime.engine import bot_token_health as bth

        async def _mock_sleep(seconds):
            raise asyncio.CancelledError()

        verify_result = {"platforms": {
            "gitcode": {"healthy": True, "error": "", "error_type": ""},
            "github": {"healthy": True, "error": "", "error_type": ""},
        }}
        repo_check = AsyncMock()
        with patch("src.kernel.lock.acquire_lock", return_value=True), \
             patch("src.kernel.lock.release_lock"), \
             patch("src.domains.runtime.engine.bot_token_health._verify_global_bot_token",
                   return_value=verify_result), \
             patch("src.domains.runtime.engine.bot_token_health._update_health_status"), \
             patch("src.domains.runtime.engine.bot_token_health._verify_repo_bot_tokens", repo_check), \
             patch("asyncio.sleep", side_effect=_mock_sleep):
            with pytest.raises(asyncio.CancelledError):
                await bth.bot_token_health_loop()
        repo_check.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_single_repo_token_error_isolated(self, caplog):
        import logging
        from src.domains.runtime.engine import bot_token_health as bth
        repos = [(f"gitcode:org/repo{i}", "gitcode") for i in range(3)]

        def flaky_verify(repo_key, provider):
            if repo_key.endswith("repo1"):
                raise RuntimeError("boom from thread wrapper")
            return None

        verify_mock = MagicMock(side_effect=flaky_verify)
        with caplog.at_level(logging.WARNING, logger="devops-bot"), \
             patch("src.kernel.session_manager.db", _fake_db([(r[0],) for r in repos])), \
             patch("src.kernel.session_manager.db_lock", MagicMock()), \
             patch("src.domains.runtime.engine.bot_token_health._verify_single_repo_token", verify_mock), \
             patch("src.domains.runtime.engine.bot_token_health.REPO_BATCH_INTERVAL", 0):
            await bth._verify_repo_bot_tokens()
        assert verify_mock.call_count == 3
        assert any("repo1" in rec.message for rec in caplog.records)

    @pytest.mark.asyncio
    async def test_empty_repos_no_verify(self):
        from src.domains.runtime.engine import bot_token_health as bth
        verify_mock = MagicMock()
        with patch("src.kernel.session_manager.db", _fake_db([])), \
             patch("src.kernel.session_manager.db_lock", MagicMock()), \
             patch("src.domains.runtime.engine.bot_token_health._verify_single_repo_token", verify_mock):
            await bth._verify_repo_bot_tokens()
        verify_mock.assert_not_called()

class TestHealthLoop:

    @pytest.mark.asyncio
    async def test_loop_acquires_lock_and_checks(self):
        async def _mock_sleep(seconds):
            raise asyncio.CancelledError()

        verify_result = {"platforms": {
            "gitcode": {"healthy": True, "error": "", "error_type": ""},
            "github": {"healthy": True, "error": "", "error_type": ""},
        }}
        with patch("src.kernel.lock.acquire_lock", return_value=True) as mock_acquire, \
             patch("src.kernel.lock.release_lock") as mock_release, \
             patch("src.domains.runtime.engine.bot_token_health._verify_global_bot_token",
                   return_value=verify_result), \
             patch("src.domains.runtime.engine.bot_token_health._update_health_status") as mock_update, \
             patch("asyncio.sleep", side_effect=_mock_sleep):
            from src.domains.runtime.engine.bot_token_health import bot_token_health_loop
            with pytest.raises(asyncio.CancelledError):
                await bot_token_health_loop()

        mock_acquire.assert_called_once_with("token_health_check", ttl=3000)
        mock_release.assert_called_once_with("token_health_check")
        mock_update.assert_called_once_with(verify_result)

    @pytest.mark.asyncio
    async def test_loop_skips_when_lock_not_acquired(self):
        async def _mock_sleep(seconds):
            raise asyncio.CancelledError()

        with patch("src.kernel.lock.acquire_lock", return_value=False), \
             patch("src.kernel.lock.release_lock") as mock_release, \
             patch("src.domains.runtime.engine.bot_token_health._verify_global_bot_token") as mock_verify, \
             patch("asyncio.sleep", side_effect=_mock_sleep):
            from src.domains.runtime.engine.bot_token_health import bot_token_health_loop
            with pytest.raises(asyncio.CancelledError):
                await bot_token_health_loop()

        mock_verify.assert_not_called()
        mock_release.assert_not_called()

    @pytest.mark.asyncio
    async def test_loop_lock_released_on_exception(self):
        async def _mock_sleep(seconds):
            raise asyncio.CancelledError()

        with patch("src.kernel.lock.acquire_lock", return_value=True), \
             patch("src.kernel.lock.release_lock") as mock_release, \
             patch("src.domains.runtime.engine.bot_token_health._verify_global_bot_token",
                   side_effect=Exception("DB error")), \
             patch("asyncio.sleep", side_effect=_mock_sleep):
            from src.domains.runtime.engine.bot_token_health import bot_token_health_loop
            with pytest.raises(asyncio.CancelledError):
                await bot_token_health_loop()

        mock_release.assert_called_once_with("token_health_check")

class TestStartBotTokenHealth:

    @pytest.mark.asyncio
    async def test_idempotent_start(self):
        from src.domains.runtime.engine.bot_token_health import start_bot_token_health, bot_token_health_loop
        loop = asyncio.get_running_loop()
        t1 = loop.create_task(bot_token_health_loop(), name="bot-token-health")
        try:
            t2 = start_bot_token_health()
            assert t2 is t1
        finally:
            t1.cancel()
            try:
                await t1
            except asyncio.CancelledError:
                pass

def _mock_provider(verify_ok: bool, err: Exception | None = None):
    from unittest.mock import MagicMock
    p = MagicMock()
    if verify_ok:
        p.verify_token.return_value = {"login": "bot"}
    else:
        p.verify_token.side_effect = err or RuntimeError("verify failed")
    return p
