"""Issue #6746 C（服务端兜底）：会话串行槽冲突回炉的计数判死闭环。

覆盖验收：
- 冲突回炉 `session_retry_count` 递增可见，达阈值（3）落 failed 且错误信息标注「会话槽异常」；
- 冲突回炉**不刷新** 900s `serial_wait_since` 基线（否则看门狗永远判不到年龄）；
- 回炉复位池路由（runtime_id=0 + 清空 pool_engine_ids），让下一轮派发排除刚拒绝的引擎；
- `errors` 留痕 SESSION_SLOT_CONFLICT（带拒绝引擎 id），可枚举归因。
"""
import sqlite3
import threading

import pytest

TID = "t_6746_conflict"
RID = 15


@pytest.fixture()
def conflict_db(monkeypatch):
    from src.domains.runtime.engine import service as svc
    test_db = sqlite3.connect(":memory:", check_same_thread=False)
    test_db.execute("PRAGMA foreign_keys=OFF")
    test_db.executescript("""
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
        serial_wait_since TEXT, session_retry_count INTEGER DEFAULT 0
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        busy_slots INTEGER DEFAULT 0, max_concurrent INTEGER DEFAULT 4
    );
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY, status TEXT
    );
    CREATE TABLE task_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, created_at TEXT, content TEXT
    );
    """)
    monkeypatch.setattr(svc, "db", test_db)
    monkeypatch.setattr(svc, "db_lock", threading.RLock())
    import src.kernel.session_manager as _sm
    import src.api.event_store as _es
    monkeypatch.setattr(_sm, "db", test_db)
    monkeypatch.setattr(_sm, "db_lock", threading.RLock())
    monkeypatch.setattr(_es, "db", test_db)
    monkeypatch.setattr(_es, "db_lock", threading.RLock())
    yield test_db
    test_db.close()


def _seed_running(c, serial_wait_since="2020-01-01T00:00:00+00:00"):
    c.execute(
        "INSERT INTO agent_runtimes (id, name, status, busy_slots) VALUES (?,?, 'online', 1)",
        (RID, "hermes:cube:r1:15"))
    c.execute(
        "INSERT INTO agent_tasks (id, runtime_id, issue_session_id, status, started_at, "
        "created_at, serial_wait_since, session_retry_count, pool_tag, pool_agent_type, "
        "pool_engine_ids, event_seq) "
        "VALUES (?,?, 'isess-6746', 'running', '2026-12-16T00:00:00+00:00', "
        "'2026-12-16T00:00:00+00:00', ?, 0, 'coding', 'coding', '15', 1)",
        (TID, RID, serial_wait_since))
    c.commit()


def test_conflict_requeue_counts_and_excludes_engine(conflict_db):
    from src.domains.runtime.engine import service as svc
    _seed_running(conflict_db)

    assert svc.requeue_task(TID, session_conflict=True) is True
    row = conflict_db.execute(
        "SELECT status, session_retry_count, runtime_id, pool_engine_ids, "
        "COALESCE(serial_wait_since,'') FROM agent_tasks WHERE id=?",
        (TID,)).fetchone()
    assert row[0] == "queued"
    assert row[1] == 1, "冲突回炉必须累加 session_retry_count"
    assert row[2] == 0 and row[3] == "", "池任务应复位路由以排除刚拒绝的引擎"
    assert row[4] == "2020-01-01T00:00:00+00:00", "冲突回炉不得刷新 900s 基线"
    errs = conflict_db.execute(
        "SELECT errors FROM agent_tasks WHERE id=?", (TID,)).fetchone()[0]
    assert "SESSION_SLOT_CONFLICT" in errs and f'"engine_id": {RID}' in errs


def test_conflict_requeue_exhausts_to_failed(conflict_db):
    from src.domains.runtime.engine import service as svc
    _seed_running(conflict_db)

    for _attempt in range(2):
        assert svc.requeue_task(TID, session_conflict=True) is True
        conflict_db.execute(
            "UPDATE agent_tasks SET status='running', "
            "started_at='2026-12-16T00:00:00+00:00' WHERE id=?", (TID,))
        conflict_db.commit()
    # 第 3 次达阈值 → 判死，不再回炉
    assert svc.requeue_task(TID, session_conflict=True) is True
    row = conflict_db.execute(
        "SELECT status, session_retry_count, result_text FROM agent_tasks WHERE id=?",
        (TID,)).fetchone()
    assert row[0] == "failed"
    assert row[1] == 3
    assert "会话槽异常" in (row[2] or "")