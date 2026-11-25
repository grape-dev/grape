"""Issue #4366：report_messages 的 agent_logs 追加化 + task_messages 移出全局锁。

覆盖上游 Spec 的验收切片：
- report_messages 不再整列读-改-写 events.agent_logs（旧列保持原值）；
- 子表单条 >8KB 截断（truncated=1）、行数 <=500、字节 <=256KB；
- 读侧 get_agent_logs 上限投影 + 新表空回退旧列；
- task_messages 并发回报 seq 连续、无重复、无丢；
- messages 写路径不持进程级全局 db_lock（源码 + 行为）；
- 存量清理迁移可回滚。
"""
import inspect
import json
import threading
import time

import pytest

from src.kernel.session_manager import db, db_lock

REPO = "gitcode:org/i4366-logs"
BASE_SEQ = 986600


@pytest.fixture(autouse=True)
def _clean_rows():
    def _purge():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_event_agent_logs WHERE event_seq BETWEEN ? AND ?",
                      (BASE_SEQ, BASE_SEQ + 50))
            c.execute("DELETE FROM grape_t_event_agent_logs_backup WHERE event_seq BETWEEN ? AND ?",
                      (BASE_SEQ, BASE_SEQ + 50))
            c.execute("DELETE FROM events WHERE seq BETWEEN ? AND ?", (BASE_SEQ, BASE_SEQ + 50))
            try:
                c.execute("DELETE FROM task_messages WHERE task_id LIKE 't4366%'")
                c.execute("DELETE FROM agent_tasks WHERE id LIKE 't4366%'")
            except Exception:
                pass
            db.commit()

    _purge()
    yield
    _purge()


def _seed_event(seq, agent_logs="[]"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, agent_logs) "
            "VALUES (?,?,?,?,?)", (seq, REPO, "issue_opened", "running", agent_logs))
        db.commit()


def _make_task(task_id="t4366-task", event_seq=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, "
            "user_id, repo_key, agent_type, event_seq) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, "s1", 1, "p", "running", 1, REPO, "vod", event_seq))
        db.commit()
    return {"id": task_id, "repo_key": REPO, "agent_type": "vod",
            "issue_id": "", "event_seq": event_seq}


# ---------------------------------------------------------------- 写侧追加

def test_append_does_not_rewrite_legacy_column():
    """旧实现 SELECT 全量 → UPDATE 整列；现在旧列必须保持原值。"""
    from src.domains.runtime.event_store import append_event_agent_logs

    huge = json.dumps([{"type": "text", "data": "x" * 5000}] * 40)
    seq = BASE_SEQ
    _seed_event(seq, huge)
    n = append_event_agent_logs(seq, [
        {"type": "step_start", "data": {"step": 1}, "ts": "t1"},
        {"type": "tool_use", "data": {"tool": "read"}, "ts": "t2"},
    ])
    assert n == 2
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT agent_logs FROM events WHERE seq=?", (seq,)).fetchone()
        rows = c.execute(
            "SELECT idx, type FROM grape_t_event_agent_logs WHERE event_seq=? ORDER BY idx",
            (seq,)).fetchall()
    assert row[0] == huge, "report_messages 不得再整列重写 events.agent_logs"
    assert [r[0] for r in rows] == [1, 2]
    assert [r[1] for r in rows] == ["step_start", "tool_use"]


def test_append_source_never_reads_legacy_column():
    """833KB 旧行存在时写入成本与行长度解耦：append 源码不得 SELECT events.agent_logs。"""
    from src.domains.runtime import event_store

    src = inspect.getsource(event_store.append_event_agent_logs)
    assert "FROM events" not in src
    assert "SELECT agent_logs" not in src
    assert "UPDATE events" not in src


def test_single_entry_over_8kb_is_truncated():
    from src.domains.runtime.event_store import (
        AGENT_LOG_ENTRY_MAX_BYTES,
        append_event_agent_logs,
    )

    seq = BASE_SEQ + 1
    _seed_event(seq)
    append_event_agent_logs(seq, [{"type": "text", "data": "y" * 20000}])
    with db_lock:
        row = db.cursor().execute(
            "SELECT LENGTH(data), truncated FROM grape_t_event_agent_logs WHERE event_seq=?",
            (seq,)).fetchone()
    assert row[1] == 1
    assert row[0] <= AGENT_LOG_ENTRY_MAX_BYTES


def test_row_cap_500():
    from src.domains.runtime.event_store import (
        AGENT_LOGS_MAX_ROWS,
        append_event_agent_logs,
    )

    seq = BASE_SEQ + 2
    _seed_event(seq)
    for batch_start in range(0, 600, 100):
        append_event_agent_logs(
            seq, [{"type": "text", "data": f"m{batch_start + i}"} for i in range(100)])
    with db_lock:
        rows = db.cursor().execute(
            "SELECT idx FROM grape_t_event_agent_logs WHERE event_seq=? ORDER BY idx",
            (seq,)).fetchall()
    assert len(rows) == AGENT_LOGS_MAX_ROWS
    idxs = [int(r[0]) for r in rows]
    assert idxs == list(range(101, 601)), f"保留最近 500 条且 idx 连续，实际 {idxs[:3]}..{idxs[-3:]}"


def test_byte_cap_256kb():
    from src.domains.runtime.event_store import (
        AGENT_LOGS_MAX_BYTES,
        append_event_agent_logs,
    )

    seq = BASE_SEQ + 3
    _seed_event(seq)
    append_event_agent_logs(seq, [{"type": "text", "data": "z" * 8000}] * 60)
    with db_lock:
        row = db.cursor().execute(
            "SELECT COUNT(*), COALESCE(SUM(LENGTH(data)),0) "
            "FROM grape_t_event_agent_logs WHERE event_seq=?", (seq,)).fetchone()
    assert int(row[1]) <= AGENT_LOGS_MAX_BYTES
    assert int(row[0]) <= 60


# ---------------------------------------------------------------- 读侧

def test_read_returns_capped_window_in_order():
    from src.domains.runtime.event_store import append_event_agent_logs, get_agent_logs

    seq = BASE_SEQ + 4
    _seed_event(seq)
    append_event_agent_logs(seq, [{"type": "text", "data": f"m{i}"} for i in range(5)])
    logs, truncated = get_agent_logs(seq, max_rows=2)
    assert [x["data"] for x in logs] == ["m3", "m4"]
    assert truncated is True
    logs_all, truncated_all = get_agent_logs(seq)
    assert [x["data"] for x in logs_all] == [f"m{i}" for i in range(5)]
    assert truncated_all is False


def test_read_falls_back_to_legacy_column():
    from src.domains.runtime.event_store import get_agent_logs

    seq = BASE_SEQ + 5
    legacy = [{"type": "text", "data": "old-a", "ts": ""},
              {"type": "text", "data": "old-b", "ts": ""}]
    _seed_event(seq, json.dumps(legacy))
    logs, truncated = get_agent_logs(seq)
    assert [x["data"] for x in logs] == ["old-a", "old-b"]
    assert truncated is False


# ---------------------------------------------------------------- messages 锁 + seq

def test_report_messages_source_has_no_global_db_lock():
    from src.domains.runtime.engine import service

    src = inspect.getsource(service.report_messages)
    assert "with _edbl" not in src
    assert not any(
        ln.strip().startswith("with db_lock") for ln in src.splitlines() if not ln.strip().startswith("#")
    ), "messages 落库不得再包在进程级全局 db_lock 内"
    assert "_messages_write_db" in src


def test_report_messages_skips_legacy_column_write():
    """report_messages 后旧 agent_logs 不变、子表有新行。"""
    from src.domains.runtime.engine import service

    seq = BASE_SEQ + 6
    _seed_event(seq, "[]")
    _make_task("t4366-log", event_seq=seq)
    service.report_messages("t4366-log", [
        {"type": "text", "data": "hello"},
        {"type": "tool_use", "data": {"tool": "read", "input": {}}},
    ])
    with db_lock:
        row = db.cursor().execute("SELECT agent_logs FROM events WHERE seq=?", (seq,)).fetchone()
        n = db.cursor().execute(
            "SELECT COUNT(*) FROM grape_t_event_agent_logs WHERE event_seq=?", (seq,)).fetchone()
    assert row[0] == "[]"
    assert int(n[0]) == 2


def test_parallel_report_messages_seq_contiguous_no_duplicates():
    from src.domains.runtime.engine import service

    _make_task("t4366-par", event_seq=None)
    n_threads, per_batch = 4, 10
    errors = []

    def _worker():
        try:
            service.report_messages(
                "t4366-par",
                [{"type": "text", "data": f"m-{threading.get_ident()}-{i}"}
                 for i in range(per_batch)])
        except Exception as e:  # pragma: no cover - 失败在断言处暴露
            errors.append(e)

    threads = [threading.Thread(target=_worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors, errors
    with db_lock:
        rows = db.cursor().execute(
            "SELECT seq FROM task_messages WHERE task_id='t4366-par' ORDER BY seq").fetchall()
    seqs = [int(r[0]) for r in rows]
    assert len(seqs) == n_threads * per_batch, "并发回报丢消息"
    assert seqs == list(range(1, n_threads * per_batch + 1)), f"seq 不连续: {seqs}"


# ---------------------------------------------------------------- 迁移清理/回滚

def test_migration_cleanup_and_rollback(tmp_path):
    """用独立 sqlite 库验证存量清理/回滚，避免污染共享测试库的其它事件。"""
    import sqlite3
    from src.domains.runtime.migrations.event_agent_logs import (
        migrate_event_agent_logs,
        rollback_cleanup,
    )

    conn = sqlite3.connect(str(tmp_path / "i4366.db"))
    try:
        conn.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, agent_logs MEDIUMTEXT)")
        seq_big, seq_small = 1, 2
        big_logs = json.dumps([{"type": "text", "data": "big-" + "x" * 500}] * 250)
        small_logs = json.dumps([{"type": "text", "data": "small"}])
        conn.execute("INSERT INTO events (seq, agent_logs) VALUES (?,?)", (seq_big, big_logs))
        conn.execute("INSERT INTO events (seq, agent_logs) VALUES (?,?)", (seq_small, small_logs))
        conn.commit()

        migrate_event_agent_logs(conn=conn)

        c = conn.cursor()
        big_left = c.execute("SELECT agent_logs FROM events WHERE seq=?", (seq_big,)).fetchone()[0]
        n_big = c.execute(
            "SELECT COUNT(*) FROM grape_t_event_agent_logs WHERE event_seq=?",
            (seq_big,)).fetchone()[0]
        assert big_left is None, "存量清理后旧列必须置 NULL"
        assert int(n_big) > 0

        stats = rollback_cleanup(conn=conn)
        assert stats["restored"] >= 1
        restored = c.execute("SELECT agent_logs FROM events WHERE seq=?", (seq_big,)).fetchone()[0]
        n_after = c.execute(
            "SELECT COUNT(*) FROM grape_t_event_agent_logs WHERE event_seq=?",
            (seq_big,)).fetchone()[0]
        assert restored == big_logs, "回滚必须从快照恢复原文"
        assert int(n_after) == 0
    finally:
        conn.close()