import datetime as dt
import sqlite3
import threading
import time as _time

import pytest

ROOT = None


@pytest.fixture()
def setup_db(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.routes.runtime as rt
    import src.domains.runtime.event_store as _es

    test_db = sqlite3.connect(":memory:", check_same_thread=False)
    test_db.executescript("""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, agent_session_id TEXT DEFAULT '', runtime_id INTEGER DEFAULT 0,
        event_seq INTEGER, issue_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        agent_type TEXT DEFAULT '', skill TEXT DEFAULT '', skill_id INTEGER DEFAULT 0,
        prompt TEXT DEFAULT '', cwd TEXT DEFAULT '', runtime_session_id TEXT DEFAULT '',
        event_type TEXT DEFAULT '', account TEXT DEFAULT '', user_id INTEGER DEFAULT 0,
        repo_gitcode_token TEXT DEFAULT '', env_extra TEXT DEFAULT '{}',
        skill_files TEXT DEFAULT '{}', server_url TEXT DEFAULT '',
        issue_session_id TEXT DEFAULT '',
        attempts INTEGER DEFAULT 0, pool_agent_type TEXT DEFAULT '',
        affinity_runtime_id INTEGER DEFAULT 0, pool_tag TEXT DEFAULT '',
        pool_engine_ids TEXT DEFAULT '',
        status TEXT DEFAULT 'queued', stream_ended INTEGER DEFAULT 0,
        exit_code INTEGER, result_text TEXT DEFAULT '', errors TEXT DEFAULT '',
        started_at TEXT, completed_at TEXT, created_at TEXT
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, busy_slots INTEGER DEFAULT 0, max_concurrent INTEGER DEFAULT 4
    );
    CREATE TABLE task_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, created_at TEXT, content TEXT
    );
    """)
    monkeypatch.setattr(svc, "db", test_db)
    monkeypatch.setattr(svc, "db_lock", threading.RLock())
    monkeypatch.setattr(rt, "db", test_db)
    monkeypatch.setattr(rt, "db_lock", svc.db_lock)
    import src.kernel.session_manager as _sm
    monkeypatch.setattr(_sm, "db", test_db)
    monkeypatch.setattr(_sm, "db_lock", svc.db_lock)
    monkeypatch.setattr(_es, "db", test_db)
    monkeypatch.setattr(_es, "db_lock", svc.db_lock)
    yield test_db
    test_db.close()


def _seed_task(c, tid, *, runtime_id=501, status="running", attempts=0,
               started_seconds_ago=700, agent_type="coding"):
    now = dt.datetime.now(dt.timezone.utc)
    started = (now - dt.timedelta(seconds=started_seconds_ago)).isoformat()
    created = (now - dt.timedelta(seconds=started_seconds_ago + 10)).isoformat()
    c.execute(
        "INSERT INTO agent_tasks (id, status, runtime_id, attempts, agent_type, "
        "pool_agent_type, agent_session_id, created_at, started_at) "
        "VALUES (?,?,?,?,?,'',?,?,?)",
        (tid, status, runtime_id, attempts, agent_type, "s-" + tid, created, started))


def _insert_message_raw(c, tid, created_at_raw, content="alive"):
    c.execute("INSERT INTO task_messages (task_id, created_at, content) VALUES (?,?,?)",
              (tid, created_at_raw, content))


def _fmt_utc(d: dt.datetime) -> str:
    return d.strftime("%Y-%m-%d %H:%M:%S")



class TestRecoverOrphansFormat:
    def test_space_format_message_within_window_not_orphaned(self, setup_db):
        from src.domains.runtime.routes.runtime import runtime_recover_orphans
        c = setup_db
        c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots, max_concurrent) "
                  "VALUES (601, 'codex', 'online', 1, 1, 4)")
        _seed_task(c, "t_1495_space", runtime_id=601)
        _insert_message_raw(c, "t_1495_space", _fmt_utc(dt.datetime.now(dt.timezone.utc)))
        setup_db.commit()

        resp = runtime_recover_orphans(601, credential_id=0)

        assert "t_1495_space" in resp["skipped_active"], \
            f"空格格式活跃行应跳过回收，实际 {resp}"
        row = c.execute("SELECT status, attempts FROM agent_tasks WHERE id='t_1495_space'").fetchone()
        assert row == ("running", 0), f"活跃任务状态/attempts 不应变，实际 {row}"

    def test_no_microsecond_iso_message_within_window_not_orphaned(self, setup_db):
        from src.domains.runtime.routes.runtime import runtime_recover_orphans
        c = setup_db
        c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots, max_concurrent) "
                  "VALUES (602, 'codex', 'online', 1, 1, 4)")
        _seed_task(c, "t_1495_iso", runtime_id=602)
        _insert_message_raw(c, "t_1495_iso", dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat())
        setup_db.commit()

        resp = runtime_recover_orphans(602, credential_id=0)

        assert "t_1495_iso" in resp["skipped_active"], \
            f"无微秒 ISO 活跃行应跳过回收，实际 {resp}"
        row = c.execute("SELECT status, attempts FROM agent_tasks WHERE id='t_1495_iso'").fetchone()
        assert row == ("running", 0), f"活跃任务状态/attempts 不应变，实际 {row}"

    def test_unparseable_message_not_active_orphan_recovered(self, setup_db):
        from src.domains.runtime.routes.runtime import runtime_recover_orphans
        c = setup_db
        c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots, max_concurrent) "
                  "VALUES (603, 'codex', 'online', 1, 1, 4)")
        _seed_task(c, "t_1495_bad", runtime_id=603)
        _insert_message_raw(c, "t_1495_bad", "not-a-timestamp")
        setup_db.commit()

        resp = runtime_recover_orphans(603, credential_id=0)

        assert "t_1495_bad" in resp["recovered"], \
            f"不可解析行不计活跃，孤儿应回炉，实际 {resp}"
        row = c.execute("SELECT status, attempts FROM agent_tasks WHERE id='t_1495_bad'").fetchone()
        assert row == ("queued", 1), f"孤儿应回炉 attempts+1，实际 {row}"



class TestClaimBackstopFormat:
    def test_space_format_message_blocks_claim_backstop(self, setup_db):
        from src.domains.runtime.engine import service
        c = setup_db
        c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots, max_concurrent) "
                  "VALUES (701, 'codex', 'online', 1, 0, 4)")
        _seed_task(c, "t_1495_cl_sp", runtime_id=701, status="dispatched")
        _insert_message_raw(c, "t_1495_cl_sp", _fmt_utc(dt.datetime.now(dt.timezone.utc)))
        setup_db.commit()

        service.claim(701)

        row = c.execute("SELECT status, attempts FROM agent_tasks WHERE id='t_1495_cl_sp'").fetchone()
        assert row == ("dispatched", 0), \
            f"空格格式活跃行应跳过 claim 兜底回收，实际 {row}"

    def test_no_microsecond_iso_message_blocks_claim_backstop(self, setup_db):
        from src.domains.runtime.engine import service
        c = setup_db
        c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots, max_concurrent) "
                  "VALUES (702, 'codex', 'online', 1, 0, 4)")
        _seed_task(c, "t_1495_cl_iso", runtime_id=702, status="dispatched")
        _insert_message_raw(c, "t_1495_cl_iso",
                            dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat())
        setup_db.commit()

        service.claim(702)

        row = c.execute("SELECT status, attempts FROM agent_tasks WHERE id='t_1495_cl_iso'").fetchone()
        assert row == ("dispatched", 0), \
            f"无微秒 ISO 活跃行应跳过 claim 兜底回收，实际 {row}"

    def test_dead_task_with_only_stale_messages_recovered_on_claim(self, setup_db):
        from src.domains.runtime.engine import service
        c = setup_db
        c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots, max_concurrent) "
                  "VALUES (703, 'codex', 'online', 1, 0, 4)")
        _seed_task(c, "t_1495_dead", runtime_id=703, status="dispatched", attempts=0)
        stale = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1200)).isoformat()
        _insert_message_raw(c, "t_1495_dead", stale, "last breath")
        setup_db.commit()

        service.claim(703)

        row = c.execute("SELECT status, attempts, runtime_id FROM agent_tasks WHERE id='t_1495_dead'").fetchone()
        assert row[1] == 1, f"真死任务应被兜底回收 attempts+1，实际 {row}"
        assert row[0] in ("queued", "running", "dispatched") and (
                row[0] != "running" or row[2] == 0 or row[2] == 703), \
            f"窗口外消息的真死任务应被兜底回收，实际 {row}"



class TestWindowConstants:
    def test_constants_single_source(self):
        from src.domains.runtime.engine import task_activity
        assert task_activity.CLAIM_ACTIVITY_WINDOW_SECONDS == 600
        assert task_activity.RECOVER_ORPHANS_ACTIVITY_WINDOW_SECONDS == 1200

    def test_recover_orphans_uses_task_activity_window(self, setup_db, monkeypatch):
        from src.domains.runtime.routes.runtime import runtime_recover_orphans
        from src.domains.runtime.engine import task_activity
        c = setup_db
        c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, busy_slots, max_concurrent) "
                  "VALUES (604, 'codex', 'online', 1, 1, 4)")
        _seed_task(c, "t_1495_win", runtime_id=604)
        mid = dt.datetime.now(dt.timezone.utc) - dt.timedelta(
            seconds=task_activity.RECOVER_ORPHANS_ACTIVITY_WINDOW_SECONDS - 60)
        _insert_message_raw(c, "t_1495_win", mid.isoformat())
        setup_db.commit()

        resp = runtime_recover_orphans(604, credential_id=0)
        assert "t_1495_win" in resp["skipped_active"], \
            f"1200s 窗口内消息应跳过回收，实际 {resp}"



def test_sqlite_default_created_at_parses_as_utc_now():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE m (id INTEGER PRIMARY KEY, created_at TEXT DEFAULT (datetime('now')))")
    conn.execute("INSERT INTO m (id) VALUES (1)")
    ts = conn.execute("SELECT created_at FROM m WHERE id=1").fetchone()[0]
    conn.close()
    from src.domains.runtime.engine.health import parse_dt
    epoch = parse_dt(ts)
    assert epoch is not None, f"SQLite 默认值不可解析: {ts!r}"
    assert abs(_time.time() - epoch) < 60, f"SQLite 默认值与当前时间偏差过大: {ts!r}"


def test_created_at_default_migration_is_noop_on_sqlite():
    from src.api.db_setup import _fn_normalize_task_messages_created_at_default as mig
    assert mig() == 0
    assert mig() == 0


def test_created_at_default_migration_expression_avoids_percent_escape():
    import inspect
    from src.api import db_setup as ds
    src = inspect.getsource(ds._fn_normalize_task_messages_created_at_default)
    alter_line = [l for l in src.splitlines() if "ALTER TABLE task_messages" in l]
    assert alter_line, "迁移内未找到 ALTER 语句"
    joined = " ".join(alter_line)
    assert "%" not in joined, f"ALTER 表达式含 %，会被 mysql_compat 转义: {joined}"
    assert "+00:00" in src and "UTC_TIMESTAMP" in src
