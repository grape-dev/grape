"""Issue #4366：report_messages 的 agent_logs 追加化 + task_messages 移出全局锁。

覆盖上游 Spec 的验收切片：
- report_messages 不再整列读-改-写 events.agent_logs（旧列保持原值）；
- 子表单条 >8KB 截断（truncated=1）、行数 <=500、字节 <=256KB；
- 读侧 get_agent_logs 上限投影 + 子表与旧列合并去重；
- task_messages 并发回报 seq 连续、无重复、无丢；
- messages 写路径不持进程级全局 db_lock（源码 + 行为）；
- 存量清理迁移可回滚。
"""
import inspect
import json
import sqlite3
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


def test_messages_write_conn_follows_topology_not_process_domain():
    """单库 SQLite 拓扑下每个线程必须各持一条连接：判据只看拓扑，不看进程域。

    回归（基线前进后 4×10 并发用例稳定复现）：原判据 `current_domain() == "runtime"`
    在非 runtime 进程/测试环境回落**共享主连接**，四个线程在同一条连接上交织隐式事务 →
    `cannot start a transaction within a transaction` / `bad parameter or other API usage`，
    重试把已插入的消息再插一遍（40 条落成 41~45 行、同内容重复）。连接选择改按
    `uses_own_dsn("runtime")` 拓扑判定后，每线程 new_sqlite_connection() 独立事务，用例稳定绿。
    """
    from src.domains.runtime.engine import service

    src = inspect.getsource(service._messages_write_db)
    assert "current_domain()" not in src, "落库连接判据不得依赖进程域，应按拓扑（uses_own_dsn）"
    assert 'uses_own_dsn("runtime")' in src
    assert "new_sqlite_connection()" in src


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


def test_migration_post_check_ignores_writes_after_cutoff(tmp_path):
    """Critical-1：迁移起始 max(seq) 之后的新旧列写入不得再判「未收敛」。"""
    import sqlite3
    from src.domains.runtime.migrations.event_agent_logs import (
        migrate_event_agent_logs,
        verify_event_agent_logs,
    )

    conn = sqlite3.connect(str(tmp_path / "i4366-cutoff.db"))
    try:
        conn.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, agent_logs MEDIUMTEXT)")
        conn.execute("INSERT INTO events (seq, agent_logs) VALUES (?,?)",
                     (10, json.dumps([{"type": "text", "data": "old"}])))
        conn.execute("INSERT INTO events (seq, agent_logs) VALUES (?,?)", (11, "[]"))
        conn.commit()

        stats = migrate_event_agent_logs(conn=conn)
        assert stats["cutoff"] == 11
        verify_event_agent_logs(conn=conn)

        # 迁移后其它实例完成 direct 任务 → 新 seq 写旧列（非 NULL）
        conn.execute("INSERT INTO events (seq, agent_logs) VALUES (?,?)",
                     (12, json.dumps([{"type": "materialize", "data": "degraded"}])))
        conn.commit()
        verify_event_agent_logs(conn=conn)

        # 存量行仍未清理（水位内）→ 必须拒绝盖章
        conn.execute("UPDATE events SET agent_logs=? WHERE seq=?", ("[]", 10))
        conn.commit()
        with pytest.raises(RuntimeError):
            verify_event_agent_logs(conn=conn)
    finally:
        conn.close()


def test_read_merges_subtable_and_legacy_column():
    """Required-1：子表非空时旧列条目仍要可见（合并而非二选一）。"""
    from src.domains.runtime.event_store import append_event_agent_logs, get_agent_logs

    seq = BASE_SEQ + 7
    _seed_event(seq, json.dumps([
        {"type": "materialize", "data": "skill degraded", "time": "t-legacy"},
        {"type": "text", "data": "early-1", "time": "t-early"},
    ]))
    append_event_agent_logs(seq, [
        {"type": "text", "data": "new-1", "ts": "t-new-1"},
        {"type": "text", "data": "new-2", "ts": "t-new-2"},
    ])
    logs, _truncated = get_agent_logs(seq)
    kinds = [(x.get("type"), x.get("data")) for x in logs]
    assert ("materialize", "skill degraded") in kinds, "终态标注被旧列读取丢弃"
    assert ("text", "early-1") in kinds
    assert ("text", "new-1") in kinds and ("text", "new-2") in kinds

    logs_map = __import__(
        "src.domains.runtime.event_store", fromlist=["get_agent_logs_map"]
    ).get_agent_logs_map([seq])
    map_kinds = [(x.get("type"), x.get("data")) for x in logs_map[seq][0]]
    assert ("materialize", "skill degraded") in map_kinds, "批量读同样必须合并旧列"


def test_rollback_batches_keyset(monkeypatch, tmp_path):
    """Required-2：回滚按 keyset 分批，不在单次锁内全表循环。"""
    import sqlite3
    from src.domains.runtime.migrations.event_agent_logs import (
        _batch_size,
        migrate_event_agent_logs,
        rollback_cleanup,
    )

    monkeypatch.setenv("GRAPE_EVENT_AGENT_LOGS_BATCH", "1")
    assert _batch_size() == 1

    conn = sqlite3.connect(str(tmp_path / "i4366-rb.db"))
    try:
        conn.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, agent_logs MEDIUMTEXT)")
        for seq in (1, 2, 3):
            conn.execute("INSERT INTO events (seq, agent_logs) VALUES (?,?)",
                         (seq, json.dumps([{"type": "text", "data": f"m{seq}"}])))
        conn.commit()
        migrate_event_agent_logs(conn=conn)
        stats = rollback_cleanup(conn=conn)
        assert stats["restored"] == 3
        assert stats["batches"] >= 3, "逐行全表在锁内 = batches 恒为 1"
    finally:
        conn.close()


class _FakeRetryCursor:
    def __init__(self, owner, fail_times, message):
        self._owner = owner
        self._fail_times = fail_times
        self._message = message

    def execute(self, sql, params=()):
        _s = sql.strip().upper()
        self._owner.executed += 1
        if _s.startswith("SELECT MAX(IDX)"):
            return self
        if _s.startswith("SELECT IDX, LENGTH"):
            return self
        return self

    def executemany(self, sql, payload):
        self._owner.insert_attempts += 1
        if self._owner.insert_attempts <= self._fail_times:
            raise sqlite3.OperationalError(self._message)
        return None

    def fetchone(self):
        return (0,)

    def fetchall(self):
        return []


class _FakeRetryDb:
    def __init__(self, fail_times, message):
        self.fail_times = fail_times
        self.message = message
        self.insert_attempts = 0
        self.executed = 0

    def cursor(self):
        return _FakeRetryCursor(self, self.fail_times, self.message)

    def rollback(self):
        return None

    def commit(self):
        return None

    def execute(self, *a, **k):
        return None


@pytest.mark.parametrize("code", ["1213", "1205"])
def test_append_retries_deadlock_and_lock_timeout(monkeypatch, code):
    """Required-3：1213/1205 与 UNIQUE 同属可重试，退避重试后不应丢整批。"""
    from src.domains.runtime import event_store

    fake = _FakeRetryDb(fail_times=2, message=f"OperationalError ({code}, 'conflict')")
    monkeypatch.setattr(event_store, "db", fake)
    monkeypatch.setattr(event_store, "db_lock", __import__("contextlib").nullcontext())
    before = event_store.agent_logs_append_drop_count()

    n = event_store.append_event_agent_logs(
        424242, [{"type": "text", "data": "retry-me"}])
    assert n == 1, "死锁/等锁超时应退避重试，不得整批丢弃"
    assert fake.insert_attempts == 3
    assert event_store.agent_logs_append_drop_count() == before


def test_append_counts_dropped_batch_after_retry_exhausted(monkeypatch):
    """Required-3：重试耗尽才丢弃，丢弃次数进计数供观测。"""
    from src.domains.runtime import event_store

    fake = _FakeRetryDb(fail_times=99, message="OperationalError (1213, 'deadlock')")
    monkeypatch.setattr(event_store, "db", fake)
    monkeypatch.setattr(event_store, "db_lock", __import__("contextlib").nullcontext())
    before = event_store.agent_logs_append_drop_count()

    n = event_store.append_event_agent_logs(
        424243, [{"type": "text", "data": "drop-me"}])
    assert n == 0
    assert fake.insert_attempts == 3, "重试次数上限仍为 3"
    assert event_store.agent_logs_append_drop_count() == before + 1


def test_backup_window_is_trimmed(monkeypatch):
    """A7（PR #2332 复审）：备份表按 event_seq 保留窗口裁剪，不会随 events 单调增长。"""
    from src.domains.runtime.migrations import event_agent_logs as mig

    monkeypatch.setattr(mig, "BACKUP_KEEP_EVENTS", 5)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_event_agent_logs_backup WHERE event_seq BETWEEN ? AND ?",
                  (BASE_SEQ, BASE_SEQ + 50))
        for off in range(10):
            c.execute(
                "INSERT OR IGNORE INTO grape_t_event_agent_logs_backup "
                "(event_seq, agent_logs, created_at) VALUES (?,?,?)",
                (BASE_SEQ + off, "[]", "2026-11-26T00:00:00+00:00"))
        db.commit()

        removed = mig._trim_backup(c, BASE_SEQ + 9)
        db.commit()
        left = [r[0] for r in c.execute(
            "SELECT event_seq FROM grape_t_event_agent_logs_backup "
            "WHERE event_seq BETWEEN ? AND ? ORDER BY event_seq",
            (BASE_SEQ, BASE_SEQ + 50)).fetchall()]

    assert removed == 5, f"应删掉最旧的 5 条，实际 {removed}"
    assert left == [BASE_SEQ + i for i in range(5, 10)], f"应保留最近 5 个事件，实际 {left}"


def test_backup_trim_is_noop_when_under_window(monkeypatch):
    from src.domains.runtime.migrations import event_agent_logs as mig

    monkeypatch.setattr(mig, "BACKUP_KEEP_EVENTS", 500)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_event_agent_logs_backup WHERE event_seq BETWEEN ? AND ?",
                  (BASE_SEQ, BASE_SEQ + 50))
        for off in range(3):
            c.execute(
                "INSERT OR IGNORE INTO grape_t_event_agent_logs_backup "
                "(event_seq, agent_logs, created_at) VALUES (?,?,?)",
                (BASE_SEQ + off, "[]", "2026-11-26T00:00:00+00:00"))
        db.commit()
        assert mig._trim_backup(c, BASE_SEQ + 2) == 0, "窗口内不应删除任何行"
        # 幂等：再裁一次仍是 0
        assert mig._trim_backup(c, BASE_SEQ + 2) == 0
        db.commit()
