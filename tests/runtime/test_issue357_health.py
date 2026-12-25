import os
import time
from unittest.mock import MagicMock, patch

import pytest



class TestConnectionPool:
    def test_pool_disabled_falls_back_to_per_thread(self):
        from src.kernel.mysql_compat import MySQLCompatDB
        db = MySQLCompatDB(host="10.0.0.1", port=3306, user="u", password="p", database="d")
        db._pool_disabled = True
        assert db._pool is None
        with patch("src.kernel.mysql_compat.pymysql.connect") as m_conn:
            m_conn.return_value.cursor.return_value = MagicMock()
            cur = db._raw_cursor()
        assert cur is not None
        assert m_conn.call_count == 1

    def test_pool_lazy_init_flag(self):
        from src.kernel.mysql_compat import MySQLCompatDB
        db = MySQLCompatDB(host="h")
        assert db._pool is None
        assert db._pool_disabled is False

    def test_pool_env_var_disables(self):
        from src.kernel.mysql_compat import MySQLCompatDB
        with patch.dict(os.environ, {"DB_POOL_DISABLED": "1"}):
            db = MySQLCompatDB(host="h")
            assert db._pool_disabled is True

    def test_pool_mode_returns_connection_on_commit(self):
        from src.kernel.mysql_compat import MySQLCompatDB
        db = MySQLCompatDB(host="h")
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_pool.connection.return_value = mock_conn
        db._pool = mock_pool

        cur = db._raw_cursor()
        assert mock_pool.connection.call_count == 1

        db.commit()
        mock_conn.commit.assert_called_once()
        mock_conn.close.assert_called_once()
        assert getattr(db._local, "conn", None) is None

    def test_pool_mode_returns_connection_on_rollback(self):
        from src.kernel.mysql_compat import MySQLCompatDB
        db = MySQLCompatDB(host="h")
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_pool.connection.return_value = mock_conn
        db._pool = mock_pool

        cur = db._raw_cursor()
        assert mock_pool.connection.call_count == 1

        db.rollback()
        mock_conn.rollback.assert_called_once()
        mock_conn.close.assert_called_once()
        assert getattr(db._local, "conn", None) is None

    def test_pool_mode_multi_write_shares_connection(self):
        from src.kernel.mysql_compat import MySQLCompatDB
        db = MySQLCompatDB(host="h")
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cur1 = MagicMock()
        mock_cur2 = MagicMock()
        mock_conn.cursor.side_effect = [mock_cur1, mock_cur2]
        mock_pool.connection.return_value = mock_conn
        db._pool = mock_pool

        cur1 = db._raw_cursor()
        assert mock_pool.connection.call_count == 1

        cur2 = db._raw_cursor()
        assert mock_pool.connection.call_count == 1

        assert mock_conn.cursor.call_count == 2

        db.commit()
        mock_conn.commit.assert_called_once()
        mock_conn.close.assert_called_once()

    def test_pool_mode_reborrows_after_commit(self):
        from src.kernel.mysql_compat import MySQLCompatDB
        db = MySQLCompatDB(host="h")
        mock_pool = MagicMock()
        mock_conn1 = MagicMock()
        mock_conn2 = MagicMock()
        mock_pool.connection.side_effect = [mock_conn1, mock_conn2]
        db._pool = mock_pool

        db._raw_cursor()
        assert mock_pool.connection.call_count == 1
        db.commit()

        db._raw_cursor()
        assert mock_pool.connection.call_count == 2
        db.commit()



class TestSceneConfigCache:
    def test_cache_put_and_get(self):
        from src.domains.mgmt.pipeline_config import _cache_put, _cache_get, _SCENE_CACHE, _SCENE_CACHE_LOCK
        _SCENE_CACHE.clear()
        _cache_put("scene1", "repo1", {"name": "Test Scene"})
        result, hit = _cache_get("scene1", "repo1")
        assert hit is True
        assert result == {"name": "Test Scene"}

    def test_cache_miss_returns_none(self):
        from src.domains.mgmt.pipeline_config import _cache_get, _SCENE_CACHE
        _SCENE_CACHE.clear()
        result, hit = _cache_get("nonexistent", "norepo")
        assert hit is False
        assert result is None

    def test_cache_expiry(self):
        from src.domains.mgmt.pipeline_config import (
            _cache_put, _cache_get, _SCENE_CACHE, _SCENE_CACHE_TTL,
        )
        _SCENE_CACHE.clear()
        _cache_put("scene1", "repo1", {"name": "Test"})
        with patch("src.domains.mgmt.pipeline_config.time.time", return_value=time.time() + _SCENE_CACHE_TTL + 1):
            result, hit = _cache_get("scene1", "repo1")
        assert hit is False
        assert result is None

    def test_invalidate_specific_key(self):
        from src.domains.mgmt.pipeline_config import (
            _cache_put, _cache_get, invalidate_scene_cache, _SCENE_CACHE,
        )
        _SCENE_CACHE.clear()
        _cache_put("scene1", "repo1", {"name": "A"})
        _cache_put("scene2", "repo1", {"name": "B"})
        invalidate_scene_cache("scene1", "repo1")
        _, hit1 = _cache_get("scene1", "repo1")
        _, hit2 = _cache_get("scene2", "repo1")
        assert hit1 is False
        assert hit2 is True

    def test_invalidate_by_repo_key(self):
        from src.domains.mgmt.pipeline_config import (
            _cache_put, _cache_get, invalidate_scene_cache, _SCENE_CACHE,
        )
        _SCENE_CACHE.clear()
        _cache_put("scene1", "repo1", {"name": "A"})
        _cache_put("scene2", "repo1", {"name": "B"})
        _cache_put("scene1", "repo2", {"name": "C"})
        invalidate_scene_cache("", "repo1")
        _, hit1 = _cache_get("scene1", "repo1")
        _, hit2 = _cache_get("scene2", "repo1")
        _, hit3 = _cache_get("scene1", "repo2")
        assert hit1 is False
        assert hit2 is False
        assert hit3 is True

    def test_invalidate_all(self):
        from src.domains.mgmt.pipeline_config import (
            _cache_put, _cache_get, invalidate_scene_cache, _SCENE_CACHE,
        )
        _cache_put("s1", "r1", {"name": "A"})
        _cache_put("s2", "r2", {"name": "B"})
        invalidate_scene_cache()
        assert len(_SCENE_CACHE) == 0

    def test_cache_none_result(self):
        from src.domains.mgmt.pipeline_config import _cache_put, _cache_get, _SCENE_CACHE
        _SCENE_CACHE.clear()
        _cache_put("missing", "repo", None)
        result, hit = _cache_get("missing", "repo")
        assert hit is True
        assert result is None



class TestTaskLock:
    def test_lock_acquired_runs_body(self):
        import asyncio
        from src.domains.runtime.engine.task_lock import run_with_distributed_lock

        body_ran = False

        async def _test():
            nonlocal body_ran
            with patch("src.kernel.lock.acquire_lock", return_value=True):
                with patch("src.kernel.lock.release_lock") as mock_release:
                    async with run_with_distributed_lock("test_task", ttl=60) as acquired:
                        body_ran = True
                        assert acquired is True
                    return mock_release

        mock_release = asyncio.run(_test())
        assert body_ran
        mock_release.assert_called_once_with("test_task")

    def test_lock_not_acquired_skips_body(self):
        import asyncio
        from src.domains.runtime.engine.task_lock import run_with_distributed_lock

        body_ran = False

        async def _test():
            nonlocal body_ran
            with patch("src.kernel.lock.acquire_lock", return_value=False):
                async with run_with_distributed_lock("test_task", ttl=60) as acquired:
                    if acquired:
                        body_ran = True
                    return acquired

        acquired = asyncio.run(_test())
        assert not body_ran
        assert acquired is False



class TestTableMaintenance:
    def test_cleanup_old_agent_tasks_fields(self):
        from src.domains.runtime.engine.table_maintenance import cleanup_old_agent_tasks_fields
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, agent_type, status, "
                "prompt, result_text, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                ("test_357_1", "test_session", 1, 0, "test", "completed",
                 "old prompt", "old result", "2020-01-01 00:00:00"),
            )
            db.commit()

        updated = cleanup_old_agent_tasks_fields()
        assert updated >= 1

        with db_lock:
            c = db.cursor()
            c.execute("SELECT prompt, result_text FROM agent_tasks WHERE id='test_357_1'")
            row = c.fetchone()
            assert row[0] == ""
            assert row[1] == ""
            c.execute("DELETE FROM agent_tasks WHERE id='test_357_1'")
            db.commit()

    def test_cleanup_old_task_messages(self, monkeypatch):
        monkeypatch.setenv("GRAPE_TASK_MESSAGES_CLEANUP_ENABLED", "1")
        from src.domains.runtime.engine.table_maintenance import cleanup_old_task_messages
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, content, created_at) "
                "VALUES (?,?,?,?,?)",
                ("test_357_task", 99999, "text", "old message", "2020-01-01 00:00:00"),
            )
            db.commit()

        deleted = cleanup_old_task_messages()
        assert deleted >= 1

        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM task_messages WHERE task_id='test_357_task'")
            count = c.fetchone()[0]
            assert count == 0
