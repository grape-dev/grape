"""Issue #6642：managed_repos 诊断列补列幂等（1060 不再每轮 WARNING）。"""
import logging

from src.domains.mgmt.user.db import _ensure_managed_repo_diagnostic_columns


class _DdlError(Exception):
    pass


_COLS = ("host_step", "host_error", "host_updated_at")


class _Rows:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeConn:
    def __init__(self, existing):
        self.existing = existing
        self.alters = []

    def cursor(self):
        return self

    def execute(self, sql, params=()):
        if sql.startswith("PRAGMA table_info"):
            return _Rows([(0, c, "text", 0, "", 0) for c in self.existing])
        if "information_schema.columns" in sql:
            return _Rows([])
        if sql.startswith("ALTER TABLE"):
            self.alters.append(sql)
            raise _DdlError('(1060, "Duplicate column name \'host_step\'")')
        return _Rows([])


def test_existing_columns_are_not_retried(caplog):
    conn = _FakeConn(_COLS)
    with caplog.at_level(logging.WARNING):
        _ensure_managed_repo_diagnostic_columns(conn)
    assert conn.alters == []
    assert "managed_repos 补充诊断列失败" not in caplog.text


def test_concurrent_duplicate_column_is_success(caplog):
    """探测后另一进程先补上（1060）→ 已达成，不告警。"""
    conn = _FakeConn(())
    with caplog.at_level(logging.WARNING):
        _ensure_managed_repo_diagnostic_columns(conn)
    assert conn.alters  # 确实尝试过补列
    assert "managed_repos 补充诊断列失败" not in caplog.text