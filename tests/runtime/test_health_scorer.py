import os
import re
import time
import json
from datetime import datetime, timedelta, timezone
import pytest
from unittest.mock import patch, MagicMock

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import health_scorer
from src.domains.runtime.engine.engine_select import pick_engine, _filter_by_health, _best_health_fallback



class TestHealthScoreComputation:

    def test_no_tasks_returns_full_score(self):
        assert health_scorer._compute_health_score(0, 0, 0) == 100

    def test_all_completed_returns_full_score(self):
        assert health_scorer._compute_health_score(10, 0, 0) == 100

    def test_all_failed_returns_zero(self):
        score = health_scorer._compute_health_score(10, 10, 10)
        assert score == 0

    def test_half_failure(self):
        score = health_scorer._compute_health_score(10, 5, 0)
        assert score == 75

    def test_consecutive_failure_penalty(self):
        assert health_scorer._compute_health_score(10, 5, 1) == 60
        assert health_scorer._compute_health_score(10, 5, 2) == 45
        assert health_scorer._compute_health_score(10, 5, 3) == 30
        assert health_scorer._compute_health_score(10, 5, 5) == 0
        assert health_scorer._compute_health_score(10, 5, 10) == 0

    def test_score_clamped_to_0_100(self):
        assert health_scorer._compute_health_score(10, 10, 10) >= 0
        assert health_scorer._compute_health_score(1, 0, 0) <= 100

    def test_low_failure_rate_high_score(self):
        score = health_scorer._compute_health_score(100, 5, 0)
        assert score == 97.5 or score == 98



class TestSmallSampleProtection:

    def test_single_failure_not_zero(self):
        score = health_scorer._compute_health_score(1, 1, 1)
        assert score == 90

    def test_small_sample_penalty_exempt(self):
        assert health_scorer._compute_health_score(3, 1, 3) == \
            health_scorer._compute_health_score(3, 1, 0)

    def test_sample_reaching_threshold_restores_full_penalty(self):
        assert health_scorer._compute_health_score(5, 5, 1) == 35
        assert health_scorer._compute_health_score(3, 1, 1) == 90
        assert health_scorer._compute_health_score(10, 5, 1) == 60

    def test_min_samples_env_configurable(self):
        import importlib
        old = os.environ.get("HEALTH_MIN_SAMPLES")
        try:
            os.environ["HEALTH_MIN_SAMPLES"] = "10"
            importlib.reload(health_scorer)
            assert health_scorer._compute_health_score(5, 1, 1) == 95
        finally:
            if old is None:
                os.environ.pop("HEALTH_MIN_SAMPLES", None)
            else:
                os.environ["HEALTH_MIN_SAMPLES"] = old
            importlib.reload(health_scorer)

    def test_is_healthy_consecutive_check_gated_by_sample(self):
        with patch.object(health_scorer, 'get_health_score') as mock_get:
            mock_get.return_value = {"health_score": 80, "consecutive_failures": 6,
                                     "total_tasks": 2}
            assert health_scorer.is_healthy(1) is True
        with patch.object(health_scorer, 'get_health_score') as mock_get:
            mock_get.return_value = {"health_score": 90, "consecutive_failures": 6,
                                     "total_tasks": 50}
            assert health_scorer.is_healthy(1) is False

    def test_is_healthy_missing_total_keeps_old_behavior(self):
        with patch.object(health_scorer, 'get_health_score') as mock_get:
            mock_get.return_value = {"health_score": 90, "consecutive_failures": 10}
            assert health_scorer.is_healthy(1) is False



class TestHealthFiltering:

    def test_filter_healthy_with_mock(self):
        with patch.object(health_scorer, 'get_health_score') as mock_get:
            def _mock_score(rid, force_refresh=False):
                if rid == 1:
                    return {"health_score": 90, "consecutive_failures": 0}
                elif rid == 2:
                    return {"health_score": 10, "consecutive_failures": 0}
                elif rid == 3:
                    return {"health_score": 50, "consecutive_failures": 0}
                return {"health_score": 100, "consecutive_failures": 0}
            mock_get.side_effect = _mock_score
            result = health_scorer.filter_healthy([1, 2, 3])
            assert 1 in result
            assert 2 not in result
            assert 3 in result

    def test_filter_healthy_consecutive_failures(self):
        with patch.object(health_scorer, 'get_health_score') as mock_get:
            mock_get.return_value = {"health_score": 90, "consecutive_failures": 10}
            result = health_scorer.filter_healthy([1])
            assert 1 not in result

    def test_best_fallback_returns_highest_score(self):
        with patch.object(health_scorer, 'get_health_scores') as mock_scores:
            mock_scores.return_value = {
                1: {"health_score": 20},
                2: {"health_score": 50},
                3: {"health_score": 10},
            }
            result = health_scorer.best_fallback([1, 2, 3])
            assert result == 2

    def test_filter_or_fallback_all_unhealthy_returns_best(self):
        with patch.object(health_scorer, 'is_healthy', return_value=False), \
             patch.object(health_scorer, 'best_fallback', return_value=2):
            result = health_scorer.filter_or_fallback([1, 2, 3])
            assert result == [2]

    def test_filter_or_fallback_some_healthy(self):
        with patch.object(health_scorer, 'is_healthy') as mock_healthy:
            mock_healthy.side_effect = lambda rid, threshold=None, force_refresh=False: rid == 1
            result = health_scorer.filter_or_fallback([1, 2, 3])
            assert result == [1]

    def test_filter_or_fallback_empty_input(self):
        assert health_scorer.filter_or_fallback([]) == []

    def test_runtime_id_zero_not_filtered(self):
        assert health_scorer.is_healthy(0) is True

    def test_filter_healthy_empty_input(self):
        assert health_scorer.filter_healthy([]) == []



class TestHealthCache:

    def test_cache_invalidation(self):
        health_scorer._cache[999] = {"score": 50, "data": {}, "expires": time.time() + 100}
        health_scorer.invalidate_cache(999)
        assert 999 not in health_scorer._cache

    def test_cache_invalidation_all(self):
        health_scorer._cache[1] = {"score": 50, "data": {}, "expires": time.time() + 100}
        health_scorer._cache[2] = {"score": 60, "data": {}, "expires": time.time() + 100}
        health_scorer.invalidate_cache(0)
        assert len(health_scorer._cache) == 0



class TestHealthPersistence:

    def test_table_exists(self):
        with db_lock:
            c = db.cursor()
            c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='runtime_health_scores'")
            row = c.fetchone()
        assert row is not None

    def test_persist_and_read(self):
        data = {
            "runtime_id": 99999,
            "health_score": 75,
            "total_tasks": 20,
            "failed_tasks": 5,
            "completed_tasks": 15,
            "consecutive_failures": 1,
            "failure_rate": 0.25,
            "last_status": "completed",
            "window_days": 7,
            "updated_at": "2026-09-13T12:00:00+00:00",
        }
        health_scorer._persist_score(data)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT health_score FROM runtime_health_scores WHERE runtime_id=?", (99999,))
            row = c.fetchone()
        assert row is not None
        assert row[0] == 75
        with db_lock:
            db.cursor().execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (99999,))
            db.commit()



class TestEngineSelectHealthFilter:

    def test_filter_by_health_passes_healthy(self):
        members = [{"runtime_id": 1}, {"runtime_id": 2}]
        with patch.object(health_scorer, 'filter_healthy', return_value=[1, 2]):
            result = _filter_by_health(members)
            assert len(result) == 2

    def test_filter_by_health_filters_unhealthy(self):
        members = [{"runtime_id": 1}, {"runtime_id": 2}]
        with patch.object(health_scorer, 'filter_healthy', return_value=[1]):
            result = _filter_by_health(members)
            assert len(result) == 1
            assert result[0]["runtime_id"] == 1

    def test_best_health_fallback(self):
        members = [{"runtime_id": 1}, {"runtime_id": 2}]
        with patch.object(health_scorer, 'best_fallback', return_value=2):
            result = _best_health_fallback(members)
            assert result == 2

    def test_filter_by_health_exception_returns_original(self):
        members = [{"runtime_id": 1}]
        with patch.object(health_scorer, 'filter_healthy', side_effect=RuntimeError("boom")):
            result = _filter_by_health(members)
            assert result == members



class TestBroadcastNoRegression:

    def test_plugin_mode_returns_zero(self):
        with patch("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode", return_value=True):
            result = pick_engine("owner/repo", "coding")
        assert result == 0

    def test_plugin_mode_not_affected_by_health(self):
        with patch("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode", return_value=True), \
             patch.object(health_scorer, 'is_healthy', return_value=False):
            result = pick_engine("owner/repo", "coding")
        assert result == 0

    def test_pick_engine_all_unhealthy_fallback(self):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE id IN (900001, 900002)")
            c.execute("DELETE FROM runtime_credentials WHERE id IN (900001)")
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN (900001, 900002)")
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, scope, status) "
                "VALUES ('test134hash', 'test134-cred', 'global', 'active')")
            cred_id = c.lastrowid
            c.execute(
                "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, installed, "
                "scope, last_seen_at) VALUES (900001, 'opencode', ?, 'online', 1, 1, 'global', datetime('now'))",
                (cred_id,))
            c.execute(
                "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, installed, "
                "scope, last_seen_at) VALUES (900002, 'hermes', ?, 'online', 1, 1, 'global', datetime('now'))",
                (cred_id,))
            c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (900001, 'all', 1)")
            c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (900002, 'all', 1)")
            db.commit()

        try:
            with patch("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode", return_value=False), \
                 patch.object(health_scorer, 'is_healthy', return_value=False), \
                 patch.object(health_scorer, 'best_fallback', return_value=900002), \
                 patch.object(health_scorer, 'get_health_score') as mock_score:
                mock_score.return_value = {"health_score": 50, "consecutive_failures": 0}
                with patch("src.domains.mgmt.pipeline_config.get_scene_engine_ids",
                           return_value=[900001, 900002]):
                    result = pick_engine("test/repo", "coding", scene_id="test-scene")
            assert result == 900002
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM agent_runtimes WHERE id IN (900001, 900002)")
                c.execute("DELETE FROM runtime_credentials WHERE id = ?", (cred_id,))
                c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN (900001, 900002)")
                db.commit()



class TestResourceStackHealth:

    def test_get_engine_health(self):
        from src.domains.runtime.engine.resource_stack import TaskResourceStack
        res = TaskResourceStack(task_id="test", cwd="/tmp")
        with patch.object(health_scorer, 'get_health_score') as mock:
            mock.return_value = {"health_score": 85, "total_tasks": 10}
            result = res.get_engine_health(1)
        assert result["health_score"] == 85

    def test_is_engine_healthy(self):
        from src.domains.runtime.engine.resource_stack import TaskResourceStack
        res = TaskResourceStack(task_id="test", cwd="/tmp")
        with patch.object(health_scorer, 'is_healthy', return_value=True):
            assert res.is_engine_healthy(1) is True

    def test_filter_healthy_engines(self):
        from src.domains.runtime.engine.resource_stack import TaskResourceStack
        res = TaskResourceStack(task_id="test", cwd="/tmp")
        with patch.object(health_scorer, 'filter_or_fallback', return_value=[1, 3]):
            result = res.filter_healthy_engines([1, 2, 3])
        assert result == [1, 3]

    def test_filter_healthy_engines_exception(self):
        from src.domains.runtime.engine.resource_stack import TaskResourceStack
        res = TaskResourceStack(task_id="test", cwd="/tmp")
        with patch.object(health_scorer, 'filter_or_fallback', side_effect=RuntimeError("boom")):
            result = res.filter_healthy_engines([1, 2, 3])
        assert result == [1, 2, 3]



class TestRecordTaskCompletion:

    def test_record_completion_refreshes_cache(self):
        health_scorer._cache[888] = {"score": 50, "data": {"health_score": 50}, "expires": time.time() + 100}
        health_scorer.record_task_completion(888, "completed")
        assert 888 in health_scorer._cache
        assert health_scorer._cache[888]["data"]["health_score"] == 0

    def test_record_failure_refreshes_cache(self):
        health_scorer._cache[777] = {"score": 50, "data": {"health_score": 50}, "expires": time.time() + 100}
        health_scorer.record_task_completion(777, "failed")
        assert 777 in health_scorer._cache
        assert health_scorer._cache[777]["data"]["health_score"] == 0

    def test_record_zero_runtime_noop(self):
        health_scorer._cache[666] = {"score": 50, "data": {}, "expires": time.time() + 100}
        health_scorer.record_task_completion(0, "completed")
        assert 666 in health_scorer._cache



class TestHeartbeatCheck:

    def test_heartbeat_timeout_score_zero(self):
        with patch.object(health_scorer, '_fetch_task_stats', return_value={
                "total": 0, "failed": 0, "completed": 0,
                "consecutive_failures": 0, "last_status": ""}), \
             patch.object(health_scorer, '_heartbeat_state', return_value={'alive': False, 'state': 'offline', 'reason': 'heartbeat_lost'}), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(910001)
        assert data["health_score"] == 0
        assert data["heartbeat_alive"] is False

    def test_no_heartbeat_record_score_zero(self):
        with patch.object(health_scorer, '_fetch_task_stats', return_value={
                "total": 10, "failed": 0, "completed": 10,
                "consecutive_failures": 0, "last_status": "completed"}), \
             patch.object(health_scorer, '_heartbeat_state', return_value={'alive': False, 'state': 'offline', 'reason': 'heartbeat_lost'}), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(910002)
        assert data["health_score"] == 0
        assert data["heartbeat_alive"] is False

    def test_heartbeat_alive_normal_score(self):
        with patch.object(health_scorer, '_fetch_task_stats', return_value={
                "total": 0, "failed": 0, "completed": 0,
                "consecutive_failures": 0, "last_status": ""}), \
             patch.object(health_scorer, '_heartbeat_state', return_value={'alive': True, 'state': 'online', 'reason': ''}), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(910003)
        assert data["health_score"] == 100
        assert data["heartbeat_alive"] is True

    def test_heartbeat_alive_with_failures(self):
        with patch.object(health_scorer, '_fetch_task_stats', return_value={
                "total": 10, "failed": 5, "completed": 5,
                "consecutive_failures": 1, "last_status": "failed"}), \
             patch.object(health_scorer, '_heartbeat_state', return_value={'alive': True, 'state': 'online', 'reason': ''}), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(910004)
        assert data["health_score"] == 60
        assert data["heartbeat_alive"] is True

    def test_heartbeat_timeout_overrides_good_stats(self):
        with patch.object(health_scorer, '_fetch_task_stats', return_value={
                "total": 100, "failed": 0, "completed": 100,
                "consecutive_failures": 0, "last_status": "completed"}), \
             patch.object(health_scorer, '_heartbeat_state', return_value={'alive': False, 'state': 'offline', 'reason': 'heartbeat_lost'}), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(910005)
        assert data["health_score"] == 0
        assert data["total_tasks"] == 100
        assert data["heartbeat_alive"] is False

    def test_heartbeat_unhealthy_engine_filtered(self):
        with patch.object(health_scorer, 'get_health_score') as mock_get:
            def _mock(rid, force_refresh=False):
                if rid == 1:
                    return {"health_score": 0, "consecutive_failures": 0,
                            "heartbeat_alive": False}
                return {"health_score": 80, "consecutive_failures": 0,
                        "heartbeat_alive": True}
            mock_get.side_effect = _mock
            result = health_scorer.filter_healthy([1, 2])
        assert 1 not in result
        assert 2 in result

    def test_all_lost_heartbeat_fallback(self):
        with patch.object(health_scorer, 'is_healthy', return_value=False), \
             patch.object(health_scorer, 'best_fallback', return_value=1):
            result = health_scorer.filter_or_fallback([1, 2, 3])
        assert result == [1]

    def test_fetch_heartbeat_null_last_seen(self):
        with patch.object(health_scorer, '_db') as mock_db, \
             patch.object(health_scorer, '_lock') as mock_lock:
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = (99, "online", None)
            mock_db.return_value.cursor.return_value = mock_cursor
            mock_lock.return_value.__enter__ = MagicMock()
            mock_lock.return_value.__exit__ = MagicMock(return_value=False)
            result = health_scorer._fetch_heartbeat(910006)
        assert result is False

    def test_fetch_heartbeat_fresh(self):
        from datetime import datetime, timezone
        fresh = datetime.now(timezone.utc).isoformat()
        with patch.object(health_scorer, '_db') as mock_db, \
             patch.object(health_scorer, '_lock') as mock_lock:
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = (99, "online", fresh)
            mock_db.return_value.cursor.return_value = mock_cursor
            mock_lock.return_value.__enter__ = MagicMock()
            mock_lock.return_value.__exit__ = MagicMock(return_value=False)
            result = health_scorer._fetch_heartbeat(910007)
        assert result is True

    def test_fetch_heartbeat_stale(self):
        from datetime import datetime, timezone, timedelta
        stale = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
        with patch.object(health_scorer, '_db') as mock_db, \
             patch.object(health_scorer, '_lock') as mock_lock:
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = (99, "online", stale)
            mock_db.return_value.cursor.return_value = mock_cursor
            mock_lock.return_value.__enter__ = MagicMock()
            mock_lock.return_value.__exit__ = MagicMock(return_value=False)
            result = health_scorer._fetch_heartbeat(910008)
        assert result is False

    def test_fetch_heartbeat_local_engine_online_true(self):
        with patch.object(health_scorer, '_db') as mock_db, \
             patch.object(health_scorer, '_lock') as mock_lock:
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = (0, "online", "2020-01-01T00:00:00+00:00")
            mock_db.return_value.cursor.return_value = mock_cursor
            mock_lock.return_value.__enter__ = MagicMock()
            mock_lock.return_value.__exit__ = MagicMock(return_value=False)
            result = health_scorer._fetch_heartbeat(910010)
        assert result is True

    def test_fetch_heartbeat_local_engine_offline_false(self):
        with patch.object(health_scorer, '_db') as mock_db, \
             patch.object(health_scorer, '_lock') as mock_lock:
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = (0, "offline", None)
            mock_db.return_value.cursor.return_value = mock_cursor
            mock_lock.return_value.__enter__ = MagicMock()
            mock_lock.return_value.__exit__ = MagicMock(return_value=False)
            result = health_scorer._fetch_heartbeat(910011)
        assert result is False

    def test_fetch_heartbeat_engine_not_exist(self):
        with patch.object(health_scorer, '_db') as mock_db, \
             patch.object(health_scorer, '_lock') as mock_lock:
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = None
            mock_db.return_value.cursor.return_value = mock_cursor
            mock_lock.return_value.__enter__ = MagicMock()
            mock_lock.return_value.__exit__ = MagicMock(return_value=False)
            result = health_scorer._fetch_heartbeat(910009)
        assert result is False



class TestHealthReset:

    def test_effective_window_start_no_reset(self):
        fixed = "2026-10-13T00:00:00+00:00"
        with patch.object(health_scorer, '_window_start', return_value=fixed), \
             patch.object(health_scorer, '_db') as mock_db, \
             patch.object(health_scorer, '_lock') as mock_lock:
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = ("",)
            mock_db.return_value.cursor.return_value = mock_cursor
            mock_lock.return_value.__enter__ = MagicMock()
            mock_lock.return_value.__exit__ = MagicMock(return_value=False)
            start = health_scorer._effective_window_start(920001)
        assert start == fixed

    def test_effective_window_start_recent_reset(self):
        from datetime import datetime, timezone, timedelta
        reset_ts = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        fixed = "2026-10-13T00:00:00+00:00"
        with patch.object(health_scorer, '_window_start', return_value=fixed), \
             patch.object(health_scorer, '_db') as mock_db, \
             patch.object(health_scorer, '_lock') as mock_lock:
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = (reset_ts,)
            mock_db.return_value.cursor.return_value = mock_cursor
            mock_lock.return_value.__enter__ = MagicMock()
            mock_lock.return_value.__exit__ = MagicMock(return_value=False)
            start = health_scorer._effective_window_start(920002)
        assert start > fixed

    def test_effective_window_start_old_reset(self):
        old_ts = "2020-01-01T00:00:00+00:00"
        fixed = "2026-10-13T00:00:00+00:00"
        with patch.object(health_scorer, '_window_start', return_value=fixed), \
             patch.object(health_scorer, '_db') as mock_db, \
             patch.object(health_scorer, '_lock') as mock_lock:
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = (old_ts,)
            mock_db.return_value.cursor.return_value = mock_cursor
            mock_lock.return_value.__enter__ = MagicMock()
            mock_lock.return_value.__exit__ = MagicMock(return_value=False)
            start = health_scorer._effective_window_start(920003)
        assert start == fixed

    def test_effective_window_start_invalid_timestamp(self):
        fixed = "2026-10-13T00:00:00+00:00"
        with patch.object(health_scorer, '_window_start', return_value=fixed), \
             patch.object(health_scorer, '_db') as mock_db, \
             patch.object(health_scorer, '_lock') as mock_lock:
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = ("not-a-date",)
            mock_db.return_value.cursor.return_value = mock_cursor
            mock_lock.return_value.__enter__ = MagicMock()
            mock_lock.return_value.__exit__ = MagicMock(return_value=False)
            start = health_scorer._effective_window_start(920004)
        assert start == fixed

    def test_reset_health_writes_reset_at_and_refreshes(self):
        test_rid = 920010
        with patch.object(health_scorer, '_db') as mock_db, \
             patch.object(health_scorer, '_lock') as mock_lock, \
             patch.object(health_scorer, 'invalidate_cache') as mock_inv, \
             patch.object(health_scorer, 'get_health_score') as mock_get:
            mock_cursor = MagicMock()
            mock_db.return_value.cursor.return_value = mock_cursor
            mock_lock.return_value.__enter__ = MagicMock()
            mock_lock.return_value.__exit__ = MagicMock(return_value=False)
            mock_get.return_value = {"runtime_id": test_rid, "health_score": 100,
                                     "consecutive_failures": 0, "heartbeat_alive": True}
            result = health_scorer.reset_health(test_rid)
        assert mock_cursor.execute.called
        updates = [c for c in mock_cursor.execute.call_args_list
                   if "UPDATE agent_runtimes" in str(c.args[0])]
        assert updates, "reset_health 应执行 UPDATE agent_runtimes"
        assert "health_reset_at" in updates[0].args[0]
        mock_inv.assert_called_once_with(test_rid)
        mock_get.assert_called_once_with(test_rid, force_refresh=True)
        assert result["health_score"] == 100

    def test_reset_health_returns_none_for_invalid_rid(self):
        with patch.object(health_scorer, '_db') as mock_db, \
             patch.object(health_scorer, '_lock') as mock_lock, \
             patch.object(health_scorer, 'get_health_score') as mock_get:
            mock_cursor = MagicMock()
            mock_db.return_value.cursor.return_value = mock_cursor
            mock_lock.return_value.__enter__ = MagicMock()
            mock_lock.return_value.__exit__ = MagicMock(return_value=False)
            result = health_scorer.reset_health(0)
        assert result is None
        mock_get.assert_not_called()



class TestResetWindowTimezone:

    RID = 99998
    TID = "t_healthreset_tz_regression"

    def _cleanup(self):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (self.TID,))
            c.execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (self.RID,))
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (self.RID,))
            db.commit()

    def setup_method(self):
        self._cleanup()
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO agent_runtimes (id, name, busy_slots, max_concurrent) VALUES (?,?,?,?)",
                      (self.RID, "healthreset-tz", 0, 4))
            _now_lit = datetime.now(timezone.utc).isoformat()
            c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, attempts, status, created_at, prompt) "
                      "VALUES (?,?,?,?,?,?,?)", (self.TID, self.TID, self.RID, 0, "failed", _now_lit, ""))
            db.commit()

    def teardown_method(self):
        self._cleanup()

    def _set_reset(self, seconds_ago):
        reset_at = (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()
        with db_lock:
            db.cursor().execute("UPDATE agent_runtimes SET health_reset_at=? WHERE id=?", (reset_at, self.RID))
            db.commit()
        return reset_at

    def test_reset_window_counts_failure_after_reset(self):
        self._set_reset(2)
        stats = health_scorer._fetch_task_stats(self.RID)
        assert stats["total"] == 1, (
            "窗口起点被 MySQL 按会话时区误解释（ISO 带 +00:00 被抬高 8 小时）→ "
            "重置后的失败任务落在窗口外，健康分不会下降"
        )
        assert stats["failed"] == 1

    def test_window_literal_is_plain_utc_datetime(self):
        self._set_reset(5)
        literal = health_scorer._to_sql_utc(health_scorer._effective_window_start(self.RID))
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", literal), literal
        now_literal = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        assert literal <= now_literal, "窗口起点不应落在未来: %s > %s（时区误解释的典型症状）" % (literal, now_literal)



class TestResetAmnestySameDay:

    RID = 99997
    TIDS = ["t_428_old_failed", "t_428_after_failed", "t_428_after_completed"]

    def _cleanup(self):
        with db_lock:
            c = db.cursor()
            for tid in self.TIDS:
                c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (self.RID,))
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (self.RID,))
            db.commit()

    def setup_method(self):
        self._cleanup()

    def teardown_method(self):
        self._cleanup()

    def _insert_task(self, tid, status, created_at, completed_at):
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, attempts, status, "
                "created_at, completed_at, prompt) VALUES (?,?,?,?,?,?,?,?)",
                (tid, tid, self.RID, 0, status, created_at, completed_at, ""))
            db.commit()

    def _set_reset(self, reset_at):
        with db_lock:
            db.cursor().execute("UPDATE agent_runtimes SET health_reset_at=? WHERE id=?",
                                (reset_at, self.RID))
            db.commit()

    def test_same_day_failed_before_reset_excluded(self):
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_runtimes (id, name, busy_slots, max_concurrent) VALUES (?,?,?,?)",
                (self.RID, "issue428-amnesty", 0, 4))
            db.commit()
        reset_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        reset_at = f"{reset_day}T12:00:00+00:00"
        self._set_reset(reset_at)
        old_failed = f"{reset_day}T11:31:00.090948+00:00"
        self._insert_task(self.TIDS[0], "failed", old_failed, old_failed)

        stats = health_scorer._fetch_task_stats(self.RID)
        assert stats["total"] == 0, (
            "重置点同日的旧失败被计入窗口（混格式比较赦免失效）: created_at=%s window=%s"
            % (old_failed, health_scorer._to_sql_utc(reset_at))
        )
        assert stats["failed"] == 0
        assert stats["consecutive_failures"] == 0
        assert stats["last_status"] == "failed"

    def test_same_day_failure_after_reset_counted(self):
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_runtimes (id, name, busy_slots, max_concurrent) VALUES (?,?,?,?)",
                (self.RID, "issue428-amnesty", 0, 4))
            db.commit()
        reset_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        reset_at = f"{reset_day}T12:00:00+00:00"
        self._set_reset(reset_at)
        new_failed = f"{reset_day}T13:05:00.123456+00:00"
        self._insert_task(self.TIDS[1], "failed", new_failed, new_failed)

        stats = health_scorer._fetch_task_stats(self.RID)
        assert stats["total"] == 1
        assert stats["failed"] == 1
        assert stats["consecutive_failures"] == 1

    def test_score_100_after_reset_with_same_day_old_failures(self):
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_runtimes (id, name, busy_slots, max_concurrent) VALUES (?,?,?,?)",
                (self.RID, "issue428-amnesty", 0, 4))
            db.commit()
        reset_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        reset_at = f"{reset_day}T12:00:00+00:00"
        self._set_reset(reset_at)
        self._insert_task(self.TIDS[0], "failed",
                          f"{reset_day}T10:00:00.000111+00:00",
                          f"{reset_day}T10:30:00.000222+00:00")
        with patch.object(health_scorer, '_heartbeat_state', return_value={'alive': True, 'state': 'online', 'reason': ''}), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(self.RID)
        assert data["health_score"] == 100
        assert data["total_tasks"] == 0
        assert data["failed_tasks"] == 0
        assert data["consecutive_failures"] == 0

    def test_ordering_with_mixed_format_history(self):
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_runtimes (id, name, busy_slots, max_concurrent) VALUES (?,?,?,?)",
                (self.RID, "issue428-amnesty", 0, 4))
            db.commit()
        reset_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self._insert_task(self.TIDS[0] + "_a", "failed",
                          f"{reset_day}T10:00:00.000111+00:00",
                          f"{reset_day}T10:00:00.000111+00:00")
        self._insert_task(self.TIDS[0] + "_b", "failed",
                          f"{reset_day}T11:00:00+00:00",
                          f"{reset_day}T11:00:00.999999+00:00")
        self._insert_task(self.TIDS[2] + "_c", "completed",
                          f"{reset_day}T13:00:00Z",
                          f"{reset_day}T13:00:00")
        self._insert_task(self.TIDS[1] + "_d", "failed",
                          f"{reset_day}T14:00:00.500000+00:00",
                          f"{reset_day}T14:00:00.500000+00:00")

        stats = health_scorer._fetch_task_stats(self.RID)
        assert stats["total"] == 4
        assert stats["failed"] == 3
        assert stats["consecutive_failures"] == 1, (
            "混合格式历史下连续失败统计错误: %s" % stats
        )
        assert stats["last_status"] == "failed"



class TestIssue498FailureDecay:

    RID = 99996
    TIDS = ["t_498_old_failed", "t_498_recent_failed", "t_498_recent_completed"]

    def _cleanup(self):
        with db_lock:
            c = db.cursor()
            for tid in self.TIDS:
                c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", (tid + "%",))
            c.execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (self.RID,))
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (self.RID,))
            db.commit()

    def setup_method(self):
        self._cleanup()

    def teardown_method(self):
        self._cleanup()

    def _insert_runtime(self):
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_runtimes (id, name, busy_slots, max_concurrent) VALUES (?,?,?,?)",
                (self.RID, "issue498-decay", 0, 4))
            db.commit()

    def _insert_task(self, tid, status, created_at, completed_at):
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, attempts, status, "
                "created_at, completed_at, prompt) VALUES (?,?,?,?,?,?,?,?)",
                (tid, tid, self.RID, 0, status, created_at, completed_at, ""))
            db.commit()

    def test_decayed_failure_clears_consecutive_and_effective(self):
        self._insert_runtime()
        old = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
        self._insert_task(self.TIDS[0], "failed", old, old)

        stats = health_scorer._fetch_task_stats(self.RID)
        assert stats["total"] == 1
        assert stats["failed"] == 1
        assert stats["failed_effective"] == 0
        assert stats["consecutive_failures"] == 0
        assert stats["last_failure_at"], "最近失败时间应留痕透出"

    def test_recent_failure_kept(self):
        self._insert_runtime()
        recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self._insert_task(self.TIDS[1], "failed", recent, recent)

        stats = health_scorer._fetch_task_stats(self.RID)
        assert stats["failed_effective"] == 1
        assert stats["consecutive_failures"] == 1

    def test_self_heal_score_recovers_and_flag_clears(self):
        self._insert_runtime()
        old = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
        self._insert_task(self.TIDS[0], "failed", old, old)

        with patch.object(health_scorer, '_heartbeat_state', return_value={'alive': True, 'state': 'online', 'reason': ''}), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(self.RID)
        assert data["health_score"] == 100
        assert data["consecutive_failures"] == 0
        assert data["failed_tasks"] == 1
        assert data["failed_tasks_effective"] == 0
        assert data["health_abnormal"] is False
        assert data["health_reason"] == ""
        assert data["last_failure_at"]

    def test_new_failure_after_heal_remarks_abnormal_path(self):
        self._insert_runtime()
        old = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
        recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self._insert_task(self.TIDS[0], "failed", old, old)
        self._insert_task(self.TIDS[1], "failed", recent, recent)

        stats = health_scorer._fetch_task_stats(self.RID)
        assert stats["failed"] == 2
        assert stats["failed_effective"] == 1
        assert stats["consecutive_failures"] == 2

    def test_decay_window_env_configurable(self):
        import importlib
        old = os.environ.get("HEALTH_FAILURE_DECAY_HOURS")
        try:
            os.environ["HEALTH_FAILURE_DECAY_HOURS"] = "1"
            importlib.reload(health_scorer)
            self._insert_runtime()
            stale = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat()
            self._insert_task(self.TIDS[1] + "_env", "failed", stale, stale)
            stats = health_scorer._fetch_task_stats(self.RID)
            assert stats["failed_effective"] == 0
            assert stats["consecutive_failures"] == 0
        finally:
            if old is None:
                os.environ.pop("HEALTH_FAILURE_DECAY_HOURS", None)
            else:
                os.environ["HEALTH_FAILURE_DECAY_HOURS"] = old
            importlib.reload(health_scorer)


class TestIssue498HealthFlag:

    def test_flag_heartbeat_lost(self):
        flag = health_scorer._derive_health_flag(
            {"heartbeat_alive": False, "health_score": 0,
             "total_tasks": 10, "consecutive_failures": 0})
        assert flag == {"health_abnormal": True, "health_reason": "heartbeat_lost"}

    def test_flag_consecutive_failures_large_sample(self):
        flag = health_scorer._derive_health_flag(
            {"heartbeat_alive": True, "health_score": 30,
             "total_tasks": 10, "consecutive_failures": 5})
        assert flag == {"health_abnormal": True, "health_reason": "consecutive_failures"}

    def test_flag_small_sample_exempt(self):
        flag = health_scorer._derive_health_flag(
            {"heartbeat_alive": True, "health_score": 90,
             "total_tasks": 2, "consecutive_failures": 6})
        assert flag == {"health_abnormal": False, "health_reason": ""}

    def test_flag_low_score(self):
        flag = health_scorer._derive_health_flag(
            {"heartbeat_alive": True, "health_score": 20,
             "total_tasks": 10, "consecutive_failures": 0})
        assert flag == {"health_abnormal": True, "health_reason": "low_score"}

    def test_flag_healthy(self):
        flag = health_scorer._derive_health_flag(
            {"heartbeat_alive": True, "health_score": 100,
             "total_tasks": 0, "consecutive_failures": 0})
        assert flag == {"health_abnormal": False, "health_reason": ""}

    def test_flag_missing_total_keeps_consecutive_check(self):
        flag = health_scorer._derive_health_flag(
            {"heartbeat_alive": True, "health_score": 90, "consecutive_failures": 5})
        assert flag == {"health_abnormal": True, "health_reason": "consecutive_failures"}

    def test_compute_and_persist_heartbeat_reason(self):
        with patch.object(health_scorer, '_fetch_task_stats', return_value={
                "total": 10, "failed": 0, "completed": 10,
                "consecutive_failures": 0, "last_status": "completed"}), \
             patch.object(health_scorer, '_heartbeat_state', return_value={'alive': False, 'state': 'offline', 'reason': 'heartbeat_lost'}), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(930001)
        assert data["health_abnormal"] is True
        assert data["health_reason"] == "heartbeat_lost"


class TestIssue498PersistColumns:

    RID = 99995

    def _cleanup(self):
        with db_lock:
            db.cursor().execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (self.RID,))
            db.commit()

    def setup_method(self):
        self._cleanup()

    def teardown_method(self):
        self._cleanup()

    def test_persist_and_read_back_new_columns(self):
        data = {
            "runtime_id": self.RID,
            "health_score": 100,
            "total_tasks": 1,
            "failed_tasks": 1,
            "failed_tasks_effective": 0,
            "completed_tasks": 0,
            "consecutive_failures": 0,
            "failure_rate": 1.0,
            "last_status": "failed",
            "last_failure_at": "2026-10-26T01:13:00+00:00",
            "window_days": 7,
            "updated_at": "2026-10-29T00:00:00+00:00",
        }
        health_scorer._persist_score(data)
        read = health_scorer.get_health_score(self.RID)
        assert read["failed_tasks"] == 1
        assert read["failed_tasks_effective"] == 0
        assert read["last_failure_at"] == "2026-10-26T01:13:00+00:00"
        assert read["health_abnormal"] is False
        assert read["health_reason"] == ""

    def test_persist_without_new_fields_degrades(self):
        data = {
            "runtime_id": self.RID,
            "health_score": 60,
            "total_tasks": 10,
            "failed_tasks": 5,
            "completed_tasks": 5,
            "consecutive_failures": 1,
            "failure_rate": 0.5,
            "last_status": "failed",
            "window_days": 7,
            "updated_at": "2026-10-29T00:00:00+00:00",
        }
        health_scorer._persist_score(data)
        read = health_scorer.get_health_score(self.RID)
        assert read["health_score"] == 60
        assert read["failed_tasks_effective"] == 0
        assert read["last_failure_at"] == ""


class TestIssue5222StallStats:

    RID = 522299
    TIDS = ["t_stall_requeue", "t_stall_failed", "t_stall_other", "t_stall_garbage"]

    def _cleanup(self):
        with db_lock:
            c = db.cursor()
            for tid in self.TIDS:
                c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (self.RID,))
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (self.RID,))
            db.commit()

    def _insert_task(self, tid, errors_raw):
        _now_lit = datetime.now(timezone.utc).isoformat()
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, attempts, status, created_at, prompt, errors) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (tid, tid, self.RID, 0, "failed", _now_lit, "", errors_raw))
            db.commit()

    def setup_method(self):
        self._cleanup()
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_runtimes (id, name, busy_slots, max_concurrent) VALUES (?,?,?,?)",
                (self.RID, "stall-stats", 0, 4))
            db.commit()

    def teardown_method(self):
        self._cleanup()

    def test_stall_stats_counts_requeue_and_finalized(self):
        self._insert_task("t_stall_requeue", json.dumps(
            [{"error_code": "NO_PROGRESS_REQUEUE", "reason": "no_activity"}]))
        self._insert_task("t_stall_failed", json.dumps(
            [{"error_code": "NO_PROGRESS_FAILED"}]))
        self._insert_task("t_stall_other", json.dumps(
            [{"error_code": "MODEL_CONFIG_ALERT"}]))
        out = health_scorer._stall_stats(self.RID)
        assert out["stall_requeues_recent"] == 1
        assert out["stall_finalized_recent"] == 1

    def test_stall_stats_exhausted_counts_as_finalized(self):
        self._insert_task("t_stall_failed", json.dumps(
            [{"error_code": "NO_PROGRESS_EXHAUSTED"}]))
        out = health_scorer._stall_stats(self.RID)
        assert out["stall_finalized_recent"] == 1
        assert out["stall_requeues_recent"] == 0

    def test_stall_stats_garbage_errors_fail_open_to_zero(self):
        self._insert_task("t_stall_garbage", "not-json[[")
        out = health_scorer._stall_stats(self.RID)
        assert out == {"stall_requeues_recent": 0, "stall_finalized_recent": 0}

    def test_stall_stats_no_rows_returns_zeroes(self):
        out = health_scorer._stall_stats(self.RID)
        assert out == {"stall_requeues_recent": 0, "stall_finalized_recent": 0}

    def test_stall_stats_db_error_fails_open(self):
        with patch.object(health_scorer, "_db", side_effect=RuntimeError("db gone")):
            out = health_scorer._stall_stats(self.RID)
        assert out == {"stall_requeues_recent": 0, "stall_finalized_recent": 0}
