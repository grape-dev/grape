"""is_mdl_timeout / ensure_column 对 2013 Lost connection 的判读（2026-11-27 生产事故回归）。

事故链：蓝实例补列 agent_tasks.run_id → INSTANT 撞 MDL 超时，驱动抛
`(2013, 'Lost connection to MySQL server during query (timed out)')` →
旧版 is_mdl_timeout 不认 → 当成「该算法不支持」降级 ALGORITHM=INPLACE →
DDL 排队队首，MySQL 把整表读写全排在它后面 → 全平台 14 分钟无响应。
"""

import pytest

from src.kernel import ddl_safety


class _Cursor:
    """记录 execute 调用的假 cursor：INSTANT 抛指定异常。"""

    def __init__(self, exc):
        self.exc = exc
        self.calls = []

    def execute(self, sql, *a, **kw):
        self.calls.append(sql)
        if "ALGORITHM=INSTANT" in sql:
            raise self.exc
        return None


def test_is_mdl_timeout_recognizes_2013_lost_connection_timeout():
    err = Exception("(2013, 'Lost connection to MySQL server during query (timed out)')")
    assert ddl_safety.is_mdl_timeout(err) is True


def test_is_mdl_timeout_keeps_legacy_signatures():
    assert ddl_safety.is_mdl_timeout(Exception("(1205, 'Lock wait timeout exceeded')")) is True
    assert ddl_safety.is_mdl_timeout(Exception("Lock wait timeout exceeded")) is True
    assert ddl_safety.is_mdl_timeout(Exception("Waiting for table metadata lock")) is True


def test_is_mdl_timeout_does_not_swallow_plain_lost_connection():
    # 纯断链（无超时字样）不是 MDL，仍走原来的降级/失败分支
    assert ddl_safety.is_mdl_timeout(Exception("(2013, 'Lost connection to MySQL server during query')")) is False


def test_ensure_column_does_not_downgrade_on_2013_mdl_timeout(monkeypatch):
    """MDL 超时必须中止，绝不能降级 INPLACE 把整表排到队首。"""
    err = Exception("(2013, 'Lost connection to MySQL server during query (timed out)')")
    cur = _Cursor(err)

    monkeypatch.setattr(ddl_safety, "table_columns", lambda c, t: [])
    monkeypatch.setattr(ddl_safety, "default_mysql_backend", lambda: True)
    monkeypatch.setattr(ddl_safety, "default_is_base_table", lambda c, t: True)

    with pytest.raises(ddl_safety.MdlWaitTimeout):
        ddl_safety.ensure_column(cur, "agent_tasks", "run_id", "varchar(64) DEFAULT ''", force=True)

    assert len(cur.calls) == 1, cur.calls
    assert "ALGORITHM=INSTANT" in cur.calls[0]
    assert not any("INPLACE" in s for s in cur.calls), cur.calls