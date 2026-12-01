"""`db_registry._CompatCursor` 必须返回游标自身（sqlite3 语义）。

回归背景（Issue：三库 lib 模式后台循环全灭）：域连接（自有 DSN）走的是
`_CompatConn`/`_CompatCursor`，而 `execute()` 原先直接把 pymysql 的返回值
（受影响行数 int）透传出去。调用点普遍写成 `c.execute(sql).fetchone()`
（例如 `src/domains/runtime/public.acquire_distributed_lock` 的锁协议第一步），
于是三库拓扑下每轮都抛 `AttributeError: 'int' object has no attribute 'fetchone'`，
skill sync / feedback reconcile / feedback status sync / table maintenance
四个后台循环全部失败，且只在分库部署暴露（单库走 MySQLCompatCursor，本来返回 self）。

约定（与 `mysql_compat.MySQLCompatCursor` 对齐）：
- `execute()` / `executemany()` → 返回游标自身；
- 需要行数的调用方读 `c.rowcount`（`exec_any` 就是这么写的）。
"""
import pytest

from src.kernel import db_registry

_EXPECTED_ROW = ("holder", 123)


class _RawCursor:
    """最小 pymysql 游标替身：execute 返回 int（这正是坑的来源）。"""

    def __init__(self):
        self.rowcount = 1
        self.lastrowid = 7
        self.description = ()

    def execute(self, sql, params=None):  # noqa: ARG002 - 故意返回 int
        return self.rowcount

    def executemany(self, sql, seq):
        return len(list(seq))

    def fetchone(self):
        return _EXPECTED_ROW

    def fetchall(self):
        return [_EXPECTED_ROW]

    def close(self):
        pass


class _RawConn:
    def __init__(self):
        self.cur = _RawCursor()

    def cursor(self, *a, **kw):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def _compat_cursor():
    return db_registry._CompatConn(_RawConn()).cursor()


def test_execute_returns_cursor_self():
    c = _compat_cursor()
    assert c.execute("SELECT 1") is c


def test_execute_then_fetchone_works():
    """锁协议的真实写法：`c.execute(...).fetchone()` 不再 AttributeError。"""
    c = _compat_cursor()
    row = c.execute("SELECT holder, expires_at FROM distributed_locks WHERE lock_key=?", ("k",)).fetchone()
    assert row == _EXPECTED_ROW


def test_executemany_returns_cursor_self():
    c = _compat_cursor()
    assert c.executemany("INSERT INTO t (a) VALUES (?)", [(1,), (2,)]) is c


def test_rowcount_still_available():
    """返回 self 不影响行数读取（exec_any / 各处 rowcount 判断）。"""
    c = _compat_cursor()
    c.execute("UPDATE t SET a=1 WHERE id=2")
    assert c.rowcount == 1


def test_mysql_dialect_translation_preserved():
    """方言翻译（? → %s / INSERT OR IGNORE）仍走 translate_sql。"""
    from src.kernel.mysql_compat import translate_sql

    c = _compat_cursor()
    assert c.execute("SELECT * FROM t WHERE a=? AND b=?", (1, 2)) is c
    assert "%s" in (translate_sql("SELECT * FROM t WHERE a=?") or "")

class _CreateIndexRawCursor:
    """记录语句并模拟 information_schema 判存（索引不存在、列类型 varchar）。"""

    def __init__(self):
        self.statements = []
        self.rowcount = 0
        self._row = None

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        if "information_schema.statistics" in sql:
            self._row = (0,)
        elif "information_schema.columns" in sql:
            self._row = ("varchar",)
        else:
            self._row = ()
        return self.rowcount

    def fetchone(self):
        return self._row

    def fetchall(self):
        return [self._row] if self._row else []

    def close(self):
        pass


class _CreateIndexRawConn:
    def __init__(self):
        self.cur = _CreateIndexRawCursor()

    def cursor(self, *a, **kw):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def test_compat_cursor_create_index_if_not_exists_routed_through_helper():
    """Issue #5182：真实缺陷路径 `_CompatCursor.execute` → `run_virtual_sql`。

    CREATE INDEX IF NOT EXISTS 必须先查 information_schema 判存再建普通索引，
    不得把 MySQL 8 不支持的 `IF NOT EXISTS` 原样下发给驱动（1064）。
    """
    conn = _CreateIndexRawConn()
    c = db_registry._CompatConn(conn).cursor()

    assert c.execute("CREATE INDEX IF NOT EXISTS idx_run ON agent_tasks(run_id)") is c

    statements = [sql for sql, _ in conn.cur.statements]
    assert any("information_schema.statistics" in s for s in statements), statements
    assert not any("IF NOT EXISTS" in s.upper() for s in statements), statements
    created = [s for s in statements if s.lstrip().upper().startswith("CREATE")]
    assert created and "idx_run" in created[0], statements


class _ErrorRawCursor:
    """execute information_schema 时抛指定异常；其余语句记账后成功。"""

    def __init__(self, exc: BaseException):
        self._exc = exc
        self.statements: list = []
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.statements.append(sql)
        if "information_schema" in sql:
            raise self._exc
        return self.rowcount

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def close(self):
        pass


class _ErrorRawConn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self, *a, **kw):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def test_server_error_propagates_without_1064_rewrite():
    """判存阶段的服务端错误（1146 表不存在）必须原样上抛。

    旧实现无条件回退原生 SQL，把原始 `CREATE INDEX IF NOT EXISTS ...` 再打一次
    驱动 → 最终只剩 1064（语法错），真实错因（表不存在）被掩盖（Issue #5182 QA Nit）。
    """
    exc = RuntimeError(1146, "Table 'grape_test.agent_tasks' doesn't exist")
    conn = _ErrorRawConn(_ErrorRawCursor(exc))
    c = db_registry._CompatConn(conn).cursor()

    with pytest.raises(RuntimeError) as ei:
        c.execute("CREATE INDEX IF NOT EXISTS idx_run ON agent_tasks(run_id)")

    assert ei.value.args[0] == 1146, ei.value
    assert not any("IF NOT EXISTS" in s.upper() for s in conn.cur.statements), (
        "服务端错误不得回退重放原始语句（否则错因被 1064 覆盖）")


def test_non_server_error_still_falls_back_to_raw():
    """兼容层自身不可用（非驱动错误）保持历史降级语义：回退原生 SQL。"""
    exc = RuntimeError("virtual layer unavailable")
    conn = _ErrorRawConn(_ErrorRawCursor(exc))
    c = db_registry._CompatConn(conn).cursor()

    assert c.execute("CREATE INDEX IF NOT EXISTS idx_run ON agent_tasks(run_id)") is c
    assert any("CREATE" in s.upper() for s in conn.cur.statements), conn.cur.statements
