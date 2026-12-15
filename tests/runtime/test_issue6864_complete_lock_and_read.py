"""Issue #6864 收口路径行为回归：行锁等待有界化 + 健康分缺列降级读。

覆盖：
1. set_task_signal 在 db-busy（locked/1205）时必须上抛（#5439/#6292 口径），
   不得吞成 False → 路由回 already 假成功（BASE 上吞 → 红）；
2. 存量库缺 zero_delivery_tasks 列时 get_health_score 降级旧列集读档、
   不落入 _compute_and_persist 现算风暴（BASE 上 1054 → 现算 → 红）。
"""
import contextlib
import sqlite3

import pytest

from src.domains.runtime.engine import health_scorer as hs
from src.domains.runtime.engine import service


class _RaisingConn:
    """所有 execute 都抛 db-busy 的假 _rt_db（模拟 InnoDB 行锁等待超时）。"""

    def cursor(self):
        return _RaisingCursor()

    def commit(self):
        pass

    def rollback(self):
        pass


class _RaisingCursor:
    def execute(self, *a, **k):
        raise sqlite3.OperationalError("database is locked")


def test_set_task_signal_raises_db_busy(monkeypatch):
    monkeypatch.setattr(service, "_rt_db", _RaisingConn())
    with pytest.raises(sqlite3.OperationalError):
        service.set_task_signal("t6864", "self_reported", "x")


_OLD_SCORES_DDL = """
CREATE TABLE runtime_health_scores (
    runtime_id          INTEGER PRIMARY KEY,
    health_score        INTEGER NOT NULL DEFAULT 100,
    total_tasks         INTEGER NOT NULL DEFAULT 0,
    failed_tasks        INTEGER NOT NULL DEFAULT 0,
    completed_tasks     INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    failure_rate        REAL NOT NULL DEFAULT 0.0,
    last_status         TEXT DEFAULT '',
    window_days         INTEGER NOT NULL DEFAULT 7,
    updated_at          TEXT DEFAULT (datetime('now'))
)"""


@pytest.fixture
def legacy_scores_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute(_OLD_SCORES_DDL)
    conn.execute(
        "INSERT INTO runtime_health_scores (runtime_id, health_score, last_status) "
        "VALUES (7, 88, 'failed')")
    conn.commit()
    monkeypatch.setattr(hs, "_db", lambda: conn)
    monkeypatch.setattr(hs, "_lock", contextlib.nullcontext)
    yield conn
    conn.close()


class _RestoreFailCursor:
    """SET 生效、还原恒失败的假游标；UPDATE 返回真实命中一行。"""

    def __init__(self):
        self.rowcount = 0
        self.statements = []
        self.restore_attempts = 0

    def execute(self, sql, params=None):
        s = " ".join(str(sql).split())
        self.statements.append(s)
        self.rowcount = 0
        if s.startswith("SELECT @@SESSION"):
            self._row = (50,)
        elif s.startswith("SET SESSION"):
            if "=3" in s:
                pass
            elif "=50" in s:
                self.restore_attempts += 1
                raise RuntimeError("restore failed (fake)")
        elif s.startswith("UPDATE"):
            self.rowcount = 1
        return self

    def fetchone(self):
        return getattr(self, "_row", None)


def test_write_point_keeps_pending_write_when_restore_fails(monkeypatch):
    """QA R1：还原 SET 失败不得回滚调用方尚未提交的写入，否则 commit 空转、结果静默丢。"""
    import src.kernel.session_manager as sm
    from src.domains.runtime import event_store as es

    rolled_back = []
    commits = []

    class _OwnerDB:
        def rollback(self_inner):
            rolled_back.append("event_store")

    class _Conn:
        def __init__(self):
            self._cur = _RestoreFailCursor()

        def cursor(self):
            return self._cur

        def commit(self):
            commits.append(1)

        def rollback(self):
            rolled_back.append("service")

    conn = _Conn()
    monkeypatch.setattr(es, "db", _OwnerDB())
    monkeypatch.setattr(sm, "_is_mysql_backend", lambda: True)
    monkeypatch.setattr(service, "_rt_db", conn)

    assert service.set_task_signal("t6864-restore", "self_reported", "x") is True
    assert conn._cur.restore_attempts == 2, "还原仍必须重试一次"
    assert rolled_back == [], "还原失败回滚了调用方待提交的写入（QA R1）"
    assert commits == [1], "调用方仍须提交这次写入"


def test_get_health_score_legacy_schema_no_compute_storm(legacy_scores_db, monkeypatch):
    computed = []
    monkeypatch.setattr(hs, "_compute_and_persist",
                        lambda rid: computed.append(rid) or None)
    data = hs.get_health_score(7, allow_compute=True)
    assert data is not None, "缺列降级读必须返回已有档，不得 1054 后转 None/现算"
    assert data["health_score"] == 88
    assert data["zero_delivery_tasks"] == 0
    assert not computed, "缺列触发 _compute_and_persist 现算风暴（Issue #6864 现场 69 次/40min）"


# ===== QA 第 5 轮审查整改（CS1-14 / CS3-01 / CS3-02）回归 =====

class _SchemaCursor:
    """真实 sqlite 游标外面套一层：主列集查询按需抛缺列/DB busy，并记账查询次数。"""

    def __init__(self, conn, fail_mode="missing_column"):
        self._conn = conn
        self._fail_mode = fail_mode
        self.full_selects = 0
        self.legacy_selects = 0
        self._cur = None

    def execute(self, sql, params=None):
        s = " ".join(str(sql).split())
        if s.startswith("SELECT") and "runtime_health_scores" in s:
            if "zero_delivery_tasks" in s:
                self.full_selects += 1
                if self._fail_mode == "missing_column":
                    raise sqlite3.OperationalError(
                        "no such column: zero_delivery_tasks")
                if self._fail_mode == "db_busy":
                    raise sqlite3.OperationalError("database is locked")
            else:
                self.legacy_selects += 1
        self._cur = self._conn.cursor()
        self._cur.execute(sql, params or ())
        return self._cur

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def __getattr__(self, item):
        return getattr(self._cur, item)


class _SchemaConn:
    def __init__(self, conn, fail_mode="missing_column"):
        self._conn = conn
        self.cursor_obj = None
        self.fail_mode = fail_mode

    def cursor(self):
        # 保持同一个游标对象，便于跨调用累计查询次数（模拟长连接的降级窗口）
        if self.cursor_obj is None:
            self.cursor_obj = _SchemaCursor(self._conn, self.fail_mode)
        return self.cursor_obj


def _reset_legacy_window():
    hs._legacy_read_until = 0.0


def test_missing_column_degrade_only_once_per_window(legacy_scores_db, monkeypatch):
    """CS3-01：缺列只探测一次，窗口内直读旧列集，不再每次都先打一条注定 1054 的 SELECT。"""
    _reset_legacy_window()
    conn = _SchemaConn(legacy_scores_db, "missing_column")
    monkeypatch.setattr(hs, "_db", lambda: conn)
    monkeypatch.setattr(hs, "_lock", contextlib.nullcontext)
    monkeypatch.setattr(hs, "_compute_and_persist", lambda rid: None)

    first = hs.get_health_score(7, allow_compute=True)
    second = hs.get_health_score(7, allow_compute=True)
    assert first and second, "缺列降级后两次读都必须返回已有档"
    cur = conn.cursor_obj
    assert cur.full_selects == 1, f"缺列探测应只发生一次，实际 {cur.full_selects} 次"
    assert cur.legacy_selects == 2, "两次读都走旧列集（读放大消除后的正向计数）"
    _reset_legacy_window()


def test_non_missing_column_error_does_not_degrade(legacy_scores_db, monkeypatch):
    """CS3-02：DB busy / 连接异常不得被降级读掩盖成「读到旧档」，须回落现算路径。"""
    _reset_legacy_window()
    conn = _SchemaConn(legacy_scores_db, "db_busy")
    computed = []
    monkeypatch.setattr(hs, "_db", lambda: conn)
    monkeypatch.setattr(hs, "_lock", contextlib.nullcontext)
    monkeypatch.setattr(hs, "_compute_and_persist",
                        lambda rid: computed.append(rid) or {"runtime_id": rid})

    data = hs.get_health_score(7, allow_compute=True)
    assert conn.cursor_obj.legacy_selects == 0, "非缺列错误走了降级读（真实故障被掩盖）"
    assert computed == [7], "非缺列错误必须维持原路径（记警告后现算）"
    assert data == {"runtime_id": 7}
    _reset_legacy_window()


def test_score_row_mapping_is_single_source(legacy_scores_db, monkeypatch):
    """CS1-14：主列集与旧列集共用同一份映射，缺的新列取默认值而非 KeyError。"""
    full_row = (88, 10, 1, 9, 1, 0.1, "failed", 7, "2026-12-15", 1, "2026-12-15", 2)
    legacy_row = full_row[:9]
    full = hs._score_row_to_dict(7, full_row, hs._SCORE_READ_COLS)
    legacy = hs._score_row_to_dict(7, legacy_row, hs._SCORE_READ_COLS_LEGACY)
    assert set(full) == set(legacy), "两种列集的读档结构必须同键"
    assert full["zero_delivery_tasks"] == 2 and legacy["zero_delivery_tasks"] == 0
    assert full["failed_tasks_effective"] == 1 and legacy["failed_tasks_effective"] == 0
    assert legacy["health_score"] == 88 and legacy["last_status"] == "failed"


# ===== QA 第 6 轮审查整改（F1 终态写 rowcount 语义 / F2 db-busy 回滚）回归 =====

class _MySQLRowSemCursor:
    """真 MySQL 语义假游标：每条 execute 都重置 rowcount（含 bounded_lock_wait 的还原 SET）。"""

    def __init__(self, started_at):
        self.started_at = started_at
        self.rowcount = 0
        self.statements = []

    def execute(self, sql, params=None):
        s = " ".join(str(sql).split())
        self.statements.append(s)
        self.rowcount = 0
        if s.startswith("SELECT @@SESSION"):
            self._row = (50,)
        elif s.startswith("SELECT status, runtime_id, started_at FROM agent_tasks"):
            self._row = ("running", 0, self.started_at)
        elif s.startswith("UPDATE agent_tasks"):
            self.rowcount = 1
        else:
            self._row = None
        return self

    def fetchone(self):
        return getattr(self, "_row", None)

    def fetchall(self):
        return []


class _RecordingConn:
    def __init__(self, cur):
        self._cur = cur
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return self._cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def _patch_mysql_service(monkeypatch, conn):
    import contextlib
    import threading
    import src.kernel.session_manager as sm
    import src.kernel.lock_instrument as li
    monkeypatch.setattr(sm, "_is_mysql_backend", lambda: True)
    monkeypatch.setattr(service, "_rt_db", conn)
    monkeypatch.setattr(service, "db_lock", threading.RLock())
    monkeypatch.setattr(li, "lock_owner", lambda *a, **k: contextlib.nullcontext())


def test_update_task_status_reads_rowcount_inside_bounded_wait(monkeypatch):
    """F1：带 expect_started_at 的终态写，UPDATE 命中 1 行时不得被还原 SET 的 rowcount=0 早退。"""
    started = "2026-12-15T00:00:00+00:00"
    cur = _MySQLRowSemCursor(started)
    conn = _RecordingConn(cur)
    _patch_mysql_service(monkeypatch, conn)
    service._update_task_status_once("t6864-f1", "running", expect_started_at=started)
    assert conn.commits == 1, "命中行却被判 rowcount=0 提前 return，未提交（F1）"
    assert any(s.startswith("SET SESSION innodb_lock_wait_timeout=50") for s in cur.statements), \
        "bounded_lock_wait 仍必须发还原 SET"


class _RollbackRecordingConn:
    def __init__(self):
        self.rollbacks = 0

    def cursor(self):
        return _RaisingCursor()

    def commit(self):
        pass

    def rollback(self):
        self.rollbacks += 1


def test_set_task_signal_rolls_back_on_db_busy(monkeypatch):
    """F2：db-busy 上抛前必须回滚，事务与行锁不得随连接带出 db_lock。"""
    conn = _RollbackRecordingConn()
    monkeypatch.setattr(service, "_rt_db", conn)
    with pytest.raises(sqlite3.OperationalError):
        service.set_task_signal("t6864-f2", "self_reported", "x")
    assert conn.rollbacks >= 1, "db-busy 上抛前未 rollback（F2）"
