import pytest
from unittest.mock import patch, MagicMock

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import health_scorer, service
from src.domains.runtime import event_store


@pytest.fixture(autouse=True)
def _cleanup_runtime():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_pend%'")
        c.execute("DELETE FROM events WHERE seq >= 96000 AND seq <= 96400")
        c.execute("DELETE FROM agent_runtimes WHERE id >= 96000 AND id <= 96400")
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id >= 96000 AND runtime_id <= 96400")
        c.execute("DELETE FROM runtime_credentials WHERE id >= 96000 AND id <= 96400")
        db.commit()
    health_scorer._cache.clear()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_pend%'")
        c.execute("DELETE FROM events WHERE seq >= 96000 AND seq <= 96400")
        c.execute("DELETE FROM agent_runtimes WHERE id >= 96000 AND id <= 96400")
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id >= 96000 AND runtime_id <= 96400")
        c.execute("DELETE FROM runtime_credentials WHERE id >= 96000 AND id <= 96400")
        db.commit()


def _seed_runtime(rid, credential_id=0, status="online", scope="global", last_seen_at=None,
                  name=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, installed, "
            "scope, owner_id, host_name, last_seen_at, org_id, max_concurrent, busy_slots) "
            "VALUES (?, ?, ?, ?, 1, 1, ?, 'pend-tester', 'pend-host', ?, "
            "COALESCE((SELECT org_id FROM agent_runtimes LIMIT 1), 1), 4, 0)",
            (rid, name or f"pend-eng-{rid}", credential_id, status, scope, last_seen_at))
        db.commit()


def _seed_event(seq, status, started_at=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, title, actor, summary, "
            "payload, status, result, created_at, started_at) "
            "VALUES (?, 'gitcode:test/pend', 'a2a_event', 'coding', 't', 'a', 's', '{}', ?, '', datetime('now'), ?)",
            (seq, status, started_at))
        db.commit()


def _enqueue_pool_task(tid, seq, pool_tag="coding"):
    from datetime import datetime, timezone
    _now_iso = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, event_seq, issue_id, repo_key, "
            "agent_type, skill, prompt, cwd, created_at, started_at, pool_tag, pool_agent_type, "
            "pool_engine_ids, agent_session_id, issue_session_id, stream_ended, self_reported, "
            "env_extra, skill_files, project_info_files, project_info_meta, knowledge_files, "
            "project_info_file_urls, knowledge_file_urls, usage_json, runtime_session_id, event_type, "
            "account, repo_gitcode_token, server_url, attempts, affinity_runtime_id, exit_code, "
            "result_text, errors, stderr, user_id) "
            "VALUES (?, 'queued', 0, ?, '#1', 'gitcode:test/pend', 'coding', 'coding', 'p', '/tmp', "
            "?, NULL, ?, 'coding', '', '[]', 's1', 'is1', 0, 0, '{}', '{}', '{}', '{}', '{}', '{}',"
            "'{}', '', 'a2a_event', '', '', '', 0, 0, NULL, '', '', '', 0)",
            (tid, seq, _now_iso, _now_iso))
        db.commit()


class TestEventStatusSemantics:

    def test_event_pending_can_be_turned_running_by_claim(self):
        seq = 96001
        _seed_event(seq, "pending")
        _seed_runtime(96001, credential_id=0, scope="global")
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (96001, 'all', 1)")
            db.commit()
        _enqueue_pool_task("t_pend_claim", seq)
        with db_lock:
            got = service.claim_by_tag("all", 96001)
        assert got is not None, "claim_by_tag 应认领 pending 池任务"
        assert got["id"] == "t_pend_claim"
        with db_lock:
            evt = db.cursor().execute("SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
        assert evt[0] == "running", f"认领成功事件应为 running, got {evt[0]}"

    def test_event_untouched_claim_returns_none(self):
        seq = 96002
        _seed_event(seq, "pending")
        _seed_runtime(96002, credential_id=99, status="online", scope="global",
                      last_seen_at="2020-01-01T00:00:00+00:00")
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (96002, 'all', 1)")
            db.commit()
        _enqueue_pool_task("t_pend_none", seq)
        with db_lock:
            got = service.claim_by_tag("all", 96002)
        assert got is None, "心跳失联远端引擎不应认领（健康闸门）"
        with db_lock:
            evt = db.cursor().execute("SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
        assert evt[0] == "pending", "未被认领事件应保持 pending"

    def test_update_task_status_running_syncs_event(self):
        seq = 96003
        _seed_event(seq, "pending")
        _enqueue_pool_task("t_pend_run", seq)
        service.update_task_status("t_pend_run", "running")
        with db_lock:
            evt = db.cursor().execute("SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
        assert evt[0] == "running", f"任务 running 应同步事件 running, got {evt[0]}"

    def test_requeue_returns_event_to_pending(self):
        seq = 96004
        _seed_event(seq, "running")
        _enqueue_pool_task("t_pend_req", seq)
        service.update_task_status("t_pend_req", "running")
        service.requeue_task("t_pend_req")
        with db_lock:
            evt = db.cursor().execute("SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
        assert evt[0] == "pending", f"requeue 后事件应为 pending, got {evt[0]}"


class TestHeartbeatLocalEngine:

    def _fetch(self, rid):
        with patch.object(health_scorer, "_db", lambda: db), \
             patch.object(health_scorer, "_lock", lambda: db_lock):
            return health_scorer._fetch_heartbeat(rid)[0]

    def test_local_engine_stale_heartbeat_still_alive(self):
        from datetime import datetime, timedelta
        rid = 96050
        old = (datetime.now().astimezone() - timedelta(seconds=900)).strftime("%Y-%m-%d %H:%M:%S")
        _seed_runtime(rid, credential_id=0, status="online", last_seen_at=old)
        assert self._fetch(rid) is True, "本机 online 引擎不应因心跳旧而失联"

    def test_remote_engine_stale_heartbeat_lost(self):
        rid = 96051
        _seed_runtime(rid, credential_id=99, status="online",
                      last_seen_at="2020-01-01T00:00:00+00:00")
        assert self._fetch(rid) is False, "远端心跳超时仍应判失联"

    def test_local_engine_offline_lost(self):
        rid = 96052
        _seed_runtime(rid, credential_id=0, status="offline")
        assert self._fetch(rid) is False, "本机离线引擎应失联"

    def test_engine_not_exist_lost(self):
        with patch.object(health_scorer, "_db", lambda: db), \
             patch.object(health_scorer, "_lock", lambda: db_lock):
            result, reason = health_scorer._fetch_heartbeat(969999)
        assert result is False and reason == "heartbeat_lost"


class TestMigrateEventStatusPending:

    def test_migrate_running_with_queued_task(self):
        from src.api.db_setup import _migrate_event_status_pending
        seq = 96301
        _seed_event(seq, "running")
        _seed_event(96302, "running")
        _enqueue_pool_task("t_pend_m1", seq)
        _migrate_event_status_pending()
        with db_lock:
            c = db.cursor()
            assert c.execute("SELECT status FROM events WHERE seq=?", (seq,)).fetchone()[0] == "pending"
            assert c.execute("SELECT status FROM events WHERE seq=?", (96302,)).fetchone()[0] == "pending"

    def test_migrate_running_with_active_task_stays(self):
        from src.api.db_setup import _migrate_event_status_pending
        seq = 96303
        _seed_event(seq, "running")
        _enqueue_pool_task("t_pend_m2", seq)
        service.update_task_status("t_pend_m2", "running")
        _migrate_event_status_pending()
        with db_lock:
            evt = db.cursor().execute("SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
        assert evt[0] == "running", "有活跃任务的事件不应被迁移为 pending"

    def test_migrate_idempotent(self):
        from src.api.db_setup import _migrate_event_status_pending
        seq = 96304
        _seed_event(seq, "running")
        _enqueue_pool_task("t_pend_m3", seq)
        _migrate_event_status_pending()
        _migrate_event_status_pending()
        with db_lock:
            evt = db.cursor().execute("SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
        assert evt[0] == "pending"

    def test_migrate_skips_system_timeline_events(self):
        from src.api.db_setup import _migrate_event_status_pending
        seq = 96305
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, agent_type, title, actor,"
                " summary, payload, status, result, created_at, started_at) "
                "VALUES (?, 'gitcode:test/pend', 'runtime_retry', 'qa', 't', 'grape-runtime',"
                " 's', '{}', 'running', '', datetime('now'), '')",
                (seq,))
            db.commit()
        _migrate_event_status_pending()
        with db_lock:
            evt = db.cursor().execute("SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
        assert evt[0] == "running", "时间线留痕事件不得被迁移为 pending（会被当成排队执行）"