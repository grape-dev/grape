import json
import sqlite3

import pytest

_TPL = """CREATE TABLE grape_t_sandbox_templates (
    id TEXT PRIMARY KEY, provider_id TEXT NOT NULL DEFAULT '', name TEXT NOT NULL,
    template_id TEXT NOT NULL, engines TEXT DEFAULT '[]', probe_status TEXT DEFAULT 'pending'
)"""
_BIND = """CREATE TABLE grape_t_engine_template_binding (
    id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, engine_type TEXT NOT NULL,
    template_id TEXT NOT NULL, status TEXT DEFAULT ''
)"""
_JOBS = """CREATE TABLE grape_t_sandbox_worker_jobs (
    id TEXT PRIMARY KEY, provider_id TEXT NOT NULL DEFAULT ''
)"""


@pytest.fixture()
def conn(tmp_path):
    c = sqlite3.connect(str(tmp_path / "p0-mig.db"))
    c.executescript(_TPL + ";" + _BIND + ";" + _JOBS + ";")
    try:
        yield c
    finally:
        c.close()


def _tpl(conn, row_id, provider_id, template_id, engines="[]", probe="pending"):
    conn.execute("INSERT INTO grape_t_sandbox_templates "
                 "(id, provider_id, name, template_id, engines, probe_status) "
                 "VALUES (?,?,?,?,?,?)",
                 (row_id, provider_id, f"n-{row_id}", template_id, engines, probe))
    conn.commit()


def _bind(conn, row_id, provider_id, engine, template_id, status="active"):
    conn.execute("INSERT INTO grape_t_engine_template_binding "
                 "(id, provider_id, engine_type, template_id, status) VALUES (?,?,?,?,?)",
                 (row_id, provider_id, engine, template_id, status))
    conn.commit()


def _ids(conn, sql):
    return [str(r[0]) for r in conn.execute(sql).fetchall()]


def _run(conn):
    from src.domains.mgmt.migrations.binding_repair import ensure_binding_repair
    ensure_binding_repair(conn=conn)


def _verify(conn):
    from src.domains.mgmt.migrations.binding_repair import verify_binding_repair
    verify_binding_repair(conn=conn)


def test_template_dedupe_keeps_max_id_including_empty_template_id(conn):
    _tpl(conn, "202601010000000001", "p1", "")
    _tpl(conn, "202601010000000002", "p1", "")
    _tpl(conn, "202601010000000003", "p1", "tid-1")
    _tpl(conn, "202601010000000004", "p1", "tid-1")
    _run(conn)
    assert _ids(conn, "SELECT id FROM grape_t_sandbox_templates ORDER BY id") == [
        "202601010000000002", "202601010000000004"]


def test_binding_dedupe_keeps_max_id(conn):
    _tpl(conn, "202601010000000001", "p1", "tid-1")
    _bind(conn, "bind-a", "p1", "engine-x", "202601010000000001")
    _bind(conn, "bind-b", "p1", "engine-x", "202601010000000001")
    _bind(conn, "bind-c", "p1", "engine-y", "202601010000000001")
    _run(conn)
    rows = _ids(conn, "SELECT id FROM grape_t_engine_template_binding ORDER BY id")
    assert rows == ["bind-b", "bind-c"], rows


def test_dedupe_clears_dangling_bindings(conn):
    _tpl(conn, "202601010000000001", "p1", "tid-1")
    _tpl(conn, "202601010000000002", "p1", "tid-1")
    _bind(conn, "bind-ghost", "p1", "engine-x", "202601010000000001")
    _bind(conn, "bind-keep", "p1", "engine-x", "202601010000000002")
    _run(conn)
    assert _ids(conn, "SELECT id FROM grape_t_sandbox_templates") == ["202601010000000002"]
    assert _ids(conn, "SELECT id FROM grape_t_engine_template_binding") == ["bind-keep"]


def test_post_check_passes_after_repair(conn):
    _tpl(conn, "202601010000000001", "p1", "")
    _tpl(conn, "202601010000000002", "p1", "")
    _bind(conn, "bind-a", "p1", "engine-x", "202601010000000002")
    _bind(conn, "bind-b", "p1", "engine-x", "202601010000000002")
    _run(conn)
    _verify(conn)


def test_engine_probe_isomorphism_and_status_normalization(conn):
    _tpl(conn, "202601010000000001", "p1", "tid-1",
         engines=json.dumps([{"engine": "hermes"}, "opencode", "hermes"]), probe="")
    _bind(conn, "bind-a", "p1", "engine-x", "202601010000000001", status="")
    _run(conn)
    row = conn.execute("SELECT engines, probe_status FROM grape_t_sandbox_templates "
                       "WHERE id='202601010000000001'").fetchone()
    assert json.loads(row[0]) == ["hermes", "opencode"]
    assert row[1] == "ok"
    assert conn.execute("SELECT status FROM grape_t_engine_template_binding").fetchone()[0] == "active"


class _Cursor:

    def __init__(self, real, boom_sql, exc):
        self._real = real
        self._boom_sql = boom_sql
        self._exc = exc

    def execute(self, sql, params=None):
        if self._boom_sql in str(sql):
            raise self._exc
        return self._real.execute(sql, params) if params is not None else self._real.execute(sql)

    def fetchall(self):
        return self._real.fetchall()

    def fetchone(self):
        return self._real.fetchone()


def test_1061_is_idempotent_and_swallowed(conn):
    from src.domains.mgmt.migrations.binding_repair import UNIQUE_INDEXES, create_unique_index
    boom = Exception(1061, "Duplicate key name 'uq_engine_template_binding'")
    cur = _Cursor(conn.cursor(), "CREATE UNIQUE INDEX", boom)
    for name, _table, ddl in UNIQUE_INDEXES:
        create_unique_index(cur, name, ddl)


def test_1062_reports_conflicting_key(conn):
    from src.domains.mgmt.migrations.binding_repair import UNIQUE_INDEXES, create_unique_index
    boom = Exception(1062, "Duplicate entry 'p1-tid-1' for key 'uq_sandbox_template_provider_template'")
    cur = _Cursor(conn.cursor(), "CREATE UNIQUE INDEX", boom)
    with pytest.raises(RuntimeError) as ei:
        for name, _table, ddl in UNIQUE_INDEXES:
            create_unique_index(cur, name, ddl)
    msg = str(ei.value)
    assert "1062" in msg and "重复键" in msg
    assert "uq_sandbox_template_provider_template" in msg


def test_unknown_error_still_raises(conn):
    from src.domains.mgmt.migrations.binding_repair import create_unique_index
    boom = Exception(1146, "Table 'x' doesn't exist")
    cur = _Cursor(conn.cursor(), "CREATE UNIQUE INDEX", boom)
    with pytest.raises(Exception) as ei:
        create_unique_index(cur, "uq_any", "CREATE UNIQUE INDEX uq_any ON t(a)")
    assert not isinstance(ei.value, RuntimeError)
    assert ei.value.args[0] == 1146
