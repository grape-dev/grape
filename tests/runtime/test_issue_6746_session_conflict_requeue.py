"""Issue #6746 C（服务端兜底）：会话串行槽冲突回炉的计数判死闭环。"""
import sqlite3
import threading
from datetime import datetime, timezone

import pytest

TID = "t_6746_conflict"
RID = 15
OTHER_RID = 16


def _build_db(with_conflict_count=True):
    tail = "        serial_wait_since TEXT"
    if with_conflict_count:
        tail += ", session_retry_count INTEGER DEFAULT 0, session_conflict_retry_count INTEGER DEFAULT 0"
    test_db = sqlite3.connect(":memory:", check_same_thread=False)
    test_db.execute("PRAGMA foreign_keys=OFF")
    test_db.executescript(
        """
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, agent_session_id TEXT DEFAULT '', runtime_id INTEGER DEFAULT 0,
        event_seq INTEGER, issue_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        agent_type TEXT DEFAULT '', skill TEXT DEFAULT '', prompt TEXT DEFAULT '',
        cwd TEXT DEFAULT '', runtime_session_id TEXT DEFAULT '',
        issue_session_id TEXT DEFAULT '', attempts INTEGER DEFAULT 0,
        pool_agent_type TEXT DEFAULT '', pool_tag TEXT DEFAULT '',
        pool_engine_ids TEXT DEFAULT '', pool_engine_uids TEXT DEFAULT '',
        pool_engine_source TEXT DEFAULT '',
        status TEXT DEFAULT 'queued', exit_code INTEGER,
        result_text TEXT DEFAULT '', errors TEXT DEFAULT '',
        started_at TEXT, completed_at TEXT, created_at TEXT,
    """
        + tail
        + """
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        busy_slots INTEGER DEFAULT 0, max_concurrent INTEGER DEFAULT 4,
        engine_uid TEXT DEFAULT ''
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, enabled INTEGER DEFAULT 1
    );
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY, status TEXT
    );
    CREATE TABLE task_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, created_at TEXT, content TEXT
    );
    """
    )
    return test_db


def _install_db(monkeypatch, test_db):
    from src.domains.runtime.engine import service as svc
    monkeypatch.setattr(svc, "db", test_db)
    monkeypatch.setattr(svc, "_rt_db", test_db)
    monkeypatch.setattr(svc, "db_lock", threading.RLock())
    import src.api.event_store as _es
    import src.kernel.session_manager as _sm
    monkeypatch.setattr(_sm, "db", test_db)
    monkeypatch.setattr(_sm, "db_lock", threading.RLock())
    monkeypatch.setattr(_es, "db", test_db)
    monkeypatch.setattr(_es, "db_lock", threading.RLock())


@pytest.fixture()
def conflict_db(monkeypatch):
    test_db = _build_db(with_conflict_count=True)
    _install_db(monkeypatch, test_db)
    yield test_db
    test_db.close()


@pytest.fixture()
def legacy_db(monkeypatch):
    test_db = _build_db(with_conflict_count=False)
    _install_db(monkeypatch, test_db)
    yield test_db
    test_db.close()


def _seed_running(c, serial_wait_since="2020-01-01T00:00:00+00:00"):
    c.execute(
        "INSERT INTO agent_runtimes (id, name, status, busy_slots) VALUES (?,?, 'online', 1)",
        (RID, "hermes:cube:r1:15"))
    c.execute(
        "INSERT INTO agent_runtimes (id, name, status, busy_slots) VALUES (?,?, 'online', 0)",
        (OTHER_RID, "hermes:cube:r1:16"))
    c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, 'coding', 1)",
              (RID,))
    c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, 'coding', 1)",
              (OTHER_RID,))
    c.execute(
        "INSERT INTO agent_tasks (id, runtime_id, issue_session_id, status, started_at, "
        "created_at, serial_wait_since, attempts, pool_tag, pool_agent_type, "
        "pool_engine_ids, event_seq) "
        "VALUES (?,?, 'isess-6746', 'running', '2026-12-16T00:00:00+00:00', "
        "'2026-12-16T00:00:00+00:00', ?, 0, 'coding', 'coding', '', 1)",
        (TID, RID, serial_wait_since))
    c.commit()


def test_conflict_requeue_counts_and_excludes_engine(conflict_db):
    from src.domains.runtime.engine import service as svc
    _seed_running(conflict_db)

    assert svc.requeue_task(TID, session_conflict=True) is True
    row = conflict_db.execute(
        "SELECT status, session_retry_count, session_conflict_retry_count, runtime_id, "
        "pool_engine_ids, COALESCE(serial_wait_since,'') FROM agent_tasks WHERE id=?",
        (TID,)).fetchone()
    assert row[0] == "queued"
    assert row[1] == 0, "冲突回炉不得占用 session_guard 的 session_retry_count"
    assert row[2] == 1, "冲突回炉必须累加独立的会话槽冲突计数"
    assert row[3] == 0 and row[4] == f"[{OTHER_RID}]", "池路由应排除刚拒绝任务的引擎"
    assert row[5] == "2020-01-01T00:00:00+00:00", "冲突回炉不得刷新 900s 基线"
    errs = conflict_db.execute(
        "SELECT errors FROM agent_tasks WHERE id=?", (TID,)).fetchone()[0]
    assert "SESSION_SLOT_CONFLICT" in errs and f'"engine_id": {RID}' in errs


def test_conflict_requeue_keeps_targeted_task_runtime(conflict_db):
    from src.domains.runtime.engine import service as svc
    _seed_running(conflict_db)
    conflict_db.execute(
        "UPDATE agent_tasks SET pool_agent_type='', runtime_id=? WHERE id=?",
        (RID, TID))
    conflict_db.commit()

    assert svc.requeue_task(TID, session_conflict=True) is True
    row = conflict_db.execute(
        "SELECT status, runtime_id, pool_engine_ids FROM agent_tasks WHERE id=?",
        (TID,)).fetchone()
    assert row[0] == "queued"
    assert row[1] == RID, "定向任务冲突回炉不得改写 runtime_id"
    assert row[2] == "", "定向任务不得被改写为候选池"


def test_conflict_requeue_exhausts_to_failed(conflict_db):
    from src.domains.runtime.engine import service as svc
    _seed_running(conflict_db)

    for _attempt in range(2):
        assert svc.requeue_task(TID, session_conflict=True) is True
        conflict_db.execute(
            "UPDATE agent_tasks SET status='running', runtime_id=?, "
            "started_at='2026-12-16T00:00:00+00:00' WHERE id=?", (RID, TID))
        conflict_db.commit()
    assert svc.requeue_task(TID, session_conflict=True) is True
    row = conflict_db.execute(
        "SELECT status, session_conflict_retry_count, result_text "
        "FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    assert row[0] == "failed"
    assert row[1] == 3
    assert "会话槽异常" in (row[2] or "")


def test_conflict_requeue_bypasses_activity_guard(conflict_db):
    from src.domains.runtime.engine import service as svc
    _seed_running(conflict_db)
    conflict_db.execute(
        "INSERT INTO task_messages (task_id, created_at, content) VALUES (?,?,?)",
        (TID, datetime.now(timezone.utc).isoformat(), "still producing"))
    conflict_db.commit()

    assert svc.requeue_task(TID) is False
    assert svc.requeue_task(TID, session_conflict=True) is True
    status = conflict_db.execute(
        "SELECT status FROM agent_tasks WHERE id=?", (TID,)).fetchone()[0]
    assert status == "queued"


def test_legacy_db_conflict_count_reaches_threshold(legacy_db):
    from src.domains.runtime.engine import service as svc
    _seed_running(legacy_db)

    for _attempt in range(2):
        assert svc.requeue_task(TID, session_conflict=True) is True
        legacy_db.execute(
            "UPDATE agent_tasks SET status='running', runtime_id=?, "
            "started_at='2026-12-16T00:00:00+00:00' WHERE id=?", (RID, TID))
        legacy_db.commit()
    assert svc.requeue_task(TID, session_conflict=True) is True
    row = legacy_db.execute(
        "SELECT status, result_text FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    assert row[0] == "failed"
    assert "会话槽异常" in (row[1] or "")