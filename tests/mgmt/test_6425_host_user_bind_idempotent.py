"""Issue #6425 复审 N1：补绑托管人的命中判定不得依赖 rowcount。

MySQL 下 `rowcount` 是「实际改变行数」（pymysql 默认未开 CLIENT.FOUND_ROWS），
对同一托管人重复补绑会得到 0 → 旧实现误判成仓库不存在并返回 404。
这里用假游标（rowcount=0 但行存在）锁住「以存在性判定命中」的契约。
"""
import threading

import pytest

from src.domains.mgmt.user import db as user_db


class _FakeCursor:
    def __init__(self, exists: bool):
        self.exists = exists
        self.rowcount = 0  # 模拟 MySQL「同值重写」语义
        self.statements: list[str] = []
        self._rows: list[tuple] = []

    def execute(self, sql, params=None):
        self.statements.append(" ".join(str(sql).split()))
        if str(sql).strip().upper().startswith("SELECT"):
            self._rows = [(1,)] if self.exists else []
        else:
            self._rows = []
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeDb:
    def __init__(self, cur):
        self._cur = cur
        self.committed = False

    def cursor(self):
        return self._cur

    def commit(self):
        self.committed = True

    def rollback(self):
        pass


@pytest.fixture()
def fake_db(monkeypatch):
    def _install(exists: bool):
        cur = _FakeCursor(exists)
        fake = _FakeDb(cur)
        monkeypatch.setattr(user_db, "_mg_db", fake)
        monkeypatch.setattr(user_db, "db_lock", threading.Lock())
        return cur, fake

    return _install


def test_rebind_same_host_user_hits_even_when_rowcount_zero(fake_db):
    """行存在 + rowcount=0（MySQL 同值重写）→ 仍应判定命中（返回 True）。"""
    cur, fake = fake_db(True)
    got = user_db.set_managed_repo_host_user("github:acme/x", 42)
    assert got is True
    assert fake.committed is True
    assert any(s.upper().startswith("SELECT") for s in cur.statements)
    assert any(s.upper().startswith("UPDATE") for s in cur.statements)


def test_missing_row_returns_false_without_update(fake_db):
    """行不存在 → 返回 False，且不得执行 UPDATE（避免空写）。"""
    cur, fake = fake_db(False)
    got = user_db.set_managed_repo_host_user("github:acme/missing", 42)
    assert got is False
    assert fake.committed is True
    assert not any(s.upper().startswith("UPDATE") for s in cur.statements)


def test_clear_host_user_also_uses_existence_check(fake_db):
    """清除（空串/0）走同一命中判定，同样不受 rowcount 影响。"""
    cur, fake = fake_db(True)
    assert user_db.set_managed_repo_host_user("gitcode:acme/y", "") is True
    assert any(s.upper().startswith("UPDATE") for s in cur.statements)