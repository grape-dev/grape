from __future__ import annotations

import pytest

from src.kernel import table_ownership as own


class _FakeConn:

    def __init__(self, tables: dict[str, tuple[str, int]], dbname: str = "app_mgmt"):
        self.tables = tables
        self.dbname = dbname
        self.dropped: list[str] = []

    def execute(self, sql: str, params=None):
        s = sql.strip()
        if "DATABASE()" in s:
            return _Cur([(self.dbname,)])
        if "information_schema.TABLES" in s:
            rows = [(n,) for n, (tt, _n) in self.tables.items() if tt == "BASE TABLE"]
            return _Cur(rows)
        if s.upper().startswith("SELECT COUNT(*)"):
            name = s.split("`")[1]
            return _Cur([(self.tables[name][1],)])
        if s.upper().startswith("DROP TABLE"):
            name = s.split("`")[1]
            self.dropped.append(name)
            self.tables.pop(name, None)
            return _Cur([])
        raise AssertionError(f"unexpected sql: {sql}")


class _Cur:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


TABLE = "grape_t_repo_credentials"
OWNER_TABLE = "managed_repos"
OTHER = "agent_tasks"


def test_s1_empty_copy_is_classified_empty(monkeypatch):
    conn = _FakeConn({TABLE: ("BASE TABLE", 0)})
    items = own.audit_foreign_copies(conn, "app_mgmt")

    assert len(items) == 1
    assert items[0]["table"] == TABLE
    assert items[0]["owner"] == "insight"
    assert items[0]["rows"] == 0
    assert items[0]["kind"] == "empty_copy"


def test_s2_divergent_copy_is_not_deletable(monkeypatch):
    conn = _FakeConn({TABLE: ("BASE TABLE", 20)})
    items = own.audit_foreign_copies(conn, "app_runtime")

    assert items and items[0]["kind"] == "divergent_copy"
    assert items[0]["rows"] == 20
    with pytest.raises(RuntimeError):
        own.drop_empty_copy(conn, TABLE)


def test_s3_view_is_not_reported(monkeypatch):
    conn = _FakeConn({TABLE: ("VIEW", 0)})
    assert own.audit_foreign_copies(conn, "app_mgmt") == []


def test_s4_owner_table_is_not_reported(monkeypatch):
    conn = _FakeConn({OWNER_TABLE: ("BASE TABLE", 262)})
    assert own.audit_foreign_copies(conn, "app_mgmt") == []


def test_s5_unknown_db_name_returns_empty(monkeypatch):
    conn = _FakeConn({TABLE: ("BASE TABLE", 0)})
    assert own.audit_foreign_copies(conn, "some_random_db") == []
    assert own.audit_foreign_copies(conn, "") == []


def test_s6_drop_empty_copy_succeeds(monkeypatch):
    conn = _FakeConn({TABLE: ("BASE TABLE", 0)})
    assert own.drop_empty_copy(conn, TABLE) is True
    assert conn.dropped == [TABLE]


def test_s7_drop_refuses_non_empty(monkeypatch):
    conn = _FakeConn({TABLE: ("BASE TABLE", 3)})
    with pytest.raises(RuntimeError) as ei:
        own.drop_empty_copy(conn, TABLE)
    assert "refuse to drop non-empty" in str(ei.value)
    assert conn.dropped == []


def test_s8_drop_refuses_unsafe_table_name(monkeypatch):
    conn = _FakeConn({})
    for bad in ("grape_t`;(DROP TABLE x)", "a b", "", "x" * 65):
        with pytest.raises(ValueError):
            own.drop_empty_copy(conn, bad)
    assert conn.dropped == []


def test_s9_migration_warns_without_touching_data(monkeypatch):
    from src.api import db_setup as D

    conn = _FakeConn({TABLE: ("BASE TABLE", 0), OTHER: ("BASE TABLE", 5)}, "app_mgmt")
    monkeypatch.setattr(D, "db", conn, raising=False)
    monkeypatch.setenv("GRAPE_TABLE_COPY_CLEANUP", "")
    monkeypatch.setattr(D.log, "warning", lambda *a, **k: None)
    monkeypatch.setattr(D, "_audit_ops_event", lambda *a, **k: None)

    D._fn_table_ownership_copy_audit()

    assert conn.dropped == [], "未开开关时不得删任何副本"


def test_s10_cleanup_switch_only_drops_empty_copies(monkeypatch):
    from src.api import db_setup as D

    conn = _FakeConn({TABLE: ("BASE TABLE", 0), OTHER: ("BASE TABLE", 5)}, "app_mgmt")
    monkeypatch.setattr(D, "db", conn, raising=False)
    monkeypatch.setenv("GRAPE_TABLE_COPY_CLEANUP", "1")
    monkeypatch.setattr(D.log, "warning", lambda *a, **k: None)
    _audits: list = []
    monkeypatch.setattr(D, "_audit_ops_event", lambda ev, det: _audits.append((ev, dict(det))))

    D._fn_table_ownership_copy_audit()

    assert conn.dropped == [TABLE], "只允许删 0 行副本"
    assert OTHER in conn.tables, "非空副本必须保留（可能是该部署真源）"
    phases = [d.get("phase") for ev, d in _audits if ev == "table_copy_cleanup"]
    assert phases == ["before", "after"], phases
    assert _audits[0][1]["table"] == TABLE and _audits[0][1]["rows"] == 0


def test_s11_unknown_rows_is_not_empty(monkeypatch):
    class _BadCountConn(_FakeConn):
        def execute(self, sql, params=None):
            if "SELECT COUNT(*)" in sql:
                raise RuntimeError("count unavailable")
            return super().execute(sql, params)

    conn = _BadCountConn({TABLE: ("BASE TABLE", 0)})
    items = own.audit_foreign_copies(conn, "app_mgmt")
    assert items and items[0]["kind"] == "unknown_rows"
    assert items[0]["rows"] == own._ROWS_UNKNOWN
    assert conn.dropped == []


def test_s12_drop_goes_through_caller_ddl_gate(monkeypatch):
    conn = _FakeConn({TABLE: ("BASE TABLE", 0)})
    seen: list = []

    def _blocked(ddl: str) -> bool:
        seen.append(ddl)
        return False

    with pytest.raises(RuntimeError) as ei:
        own.drop_empty_copy(conn, TABLE, execute_ddl=_blocked)
    assert "cleanup gate" in str(ei.value)
    assert seen == [f"DROP TABLE `{TABLE}`"]
    assert conn.dropped == [], "门槛拦截时不得真正 DROP"


def test_s13_cleanup_gate_blocked_does_not_stamp(monkeypatch):
    from src.api import db_setup as D

    conn = _FakeConn({TABLE: ("BASE TABLE", 0)}, "app_mgmt")
    monkeypatch.setattr(D, "db", conn, raising=False)
    monkeypatch.setenv("GRAPE_TABLE_COPY_CLEANUP", "1")
    monkeypatch.setattr(D.log, "warning", lambda *a, **k: None)
    monkeypatch.setattr(D, "_audit_ops_event", lambda *a, **k: None)
    monkeypatch.setattr(D, "_cleanup_gate_passed", lambda: False)

    with pytest.raises(RuntimeError) as ei:
        D._fn_table_ownership_copy_audit()
    assert "gate" in str(ei.value)
    assert conn.dropped == []


def test_s14_cleanup_failure_does_not_stamp(monkeypatch):
    from src.api import db_setup as D

    conn = _FakeConn({TABLE: ("BASE TABLE", 0)}, "app_mgmt")
    monkeypatch.setattr(D, "db", conn, raising=False)
    monkeypatch.setenv("GRAPE_TABLE_COPY_CLEANUP", "1")
    monkeypatch.setattr(D.log, "warning", lambda *a, **k: None)
    monkeypatch.setattr(D, "_audit_ops_event", lambda *a, **k: None)
    monkeypatch.setattr(D, "_cleanup_gate_passed", lambda: True)
    monkeypatch.setattr(own, "drop_empty_copy",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))

    with pytest.raises(RuntimeError) as ei:
        D._fn_table_ownership_copy_audit()
    assert "incomplete" in str(ei.value)


def test_s15_audit_unavailable_is_not_clean(monkeypatch):
    from src.api import db_setup as D

    class _NoSchemaConn(_FakeConn):
        def execute(self, sql, params=None):
            if "information_schema" in sql:
                raise RuntimeError("no information_schema")
            return super().execute(sql, params)

    conn = _NoSchemaConn({TABLE: ("BASE TABLE", 0)}, "app_mgmt")
    monkeypatch.setattr(D, "db", conn, raising=False)
    monkeypatch.setattr(D.log, "warning", lambda *a, **k: None)
    monkeypatch.setattr(D, "_audit_ops_event", lambda *a, **k: None)

    with pytest.raises(RuntimeError) as ei:
        D._fn_table_ownership_copy_audit()
    assert "无法审计" in str(ei.value) or "information_schema" in str(ei.value)

    assert own.audit_foreign_copies(conn, "app_mgmt") == []
