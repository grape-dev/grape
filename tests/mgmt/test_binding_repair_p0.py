"""fix 1：binding_repair 迁移（202612230007）的 P0 回归。

审查结论（P0）：
1. ``grape_t_engine_template_binding`` 建唯一索引前**没有去重** → 存量重复直接
   1062、迁移失败（且当时是「静默跳过」式吞错）；
2. 模板去重集合带 ``template_id<>''`` 过滤，而唯一索引与 post_check 不带 → 空
   ``template_id`` 重复行让三处永远对不上（建索引撞 1062 / post_check 永红）；
3. 建索引吞所有「duplicate key name / already exists」，把真 1062 也吞了。

本文件在独立 SQLite 库上直接跑迁移函数：
- 两表都按 MAX(id) 去重，且空 template_id 也参与去重；
- 去重留下的悬空 binding 被清掉；
- post_check 通过（三处同口径）；
- 1061 幂等放行；1062 显式报冲突键（含索引名）而不是静默跳过。
"""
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
    """空 template_id 与正常 template_id 同一口径：只留 MAX(id)。"""
    _tpl(conn, "202601010000000001", "p1", "")
    _tpl(conn, "202601010000000002", "p1", "")
    _tpl(conn, "202601010000000003", "p1", "tid-1")
    _tpl(conn, "202601010000000004", "p1", "tid-1")
    _run(conn)
    assert _ids(conn, "SELECT id FROM grape_t_sandbox_templates ORDER BY id") == [
        "202601010000000002", "202601010000000004"]


def test_binding_dedupe_keeps_max_id(conn):
    """三元组同键只留 MAX(id)；不同三元组的行不受影响。"""
    _tpl(conn, "202601010000000001", "p1", "tid-1")
    _bind(conn, "bind-a", "p1", "engine-x", "202601010000000001")
    _bind(conn, "bind-b", "p1", "engine-x", "202601010000000001")
    _bind(conn, "bind-c", "p1", "engine-y", "202601010000000001")
    _run(conn)
    rows = _ids(conn, "SELECT id FROM grape_t_engine_template_binding ORDER BY id")
    assert rows == ["bind-b", "bind-c"], rows


def test_dedupe_clears_dangling_bindings(conn):
    """模板去重删掉的 id，其 binding 必须一起清（否则留下幽灵绑定）。"""
    _tpl(conn, "202601010000000001", "p1", "tid-1")   # 被去重删掉（保留 MAX）
    _tpl(conn, "202601010000000002", "p1", "tid-1")
    _bind(conn, "bind-ghost", "p1", "engine-x", "202601010000000001")
    _bind(conn, "bind-keep", "p1", "engine-x", "202601010000000002")
    _run(conn)
    assert _ids(conn, "SELECT id FROM grape_t_sandbox_templates") == ["202601010000000002"]
    assert _ids(conn, "SELECT id FROM grape_t_engine_template_binding") == ["bind-keep"]


def test_post_check_passes_after_repair(conn):
    """三处同口径：跑完迁移后 post_check 必须过（旧实现空 template_id 会永红）。"""
    _tpl(conn, "202601010000000001", "p1", "")
    _tpl(conn, "202601010000000002", "p1", "")
    _bind(conn, "bind-a", "p1", "engine-x", "202601010000000002")
    _bind(conn, "bind-b", "p1", "engine-x", "202601010000000002")
    _run(conn)
    _verify(conn)  # 不抛即通过


def test_engine_probe_isomorphism_and_status_normalization(conn):
    """既有行为不回退：engines 归一 + 空 status → active + probe 同构。"""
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
    """最小游标替身：只对指定 SQL 抛异常，其余转发给真游标。"""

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
    """索引已存在（1061 Duplicate key name）→ 幂等放行，不报错。"""
    from src.domains.mgmt.migrations.binding_repair import UNIQUE_INDEXES, create_unique_index
    boom = Exception(1061, "Duplicate key name 'uq_engine_template_binding'")
    cur = _Cursor(conn.cursor(), "CREATE UNIQUE INDEX", boom)
    for name, _table, ddl in UNIQUE_INDEXES:
        create_unique_index(cur, name, ddl)  # 不抛


def test_1062_reports_conflicting_key(conn):
    """真 1062（仍有重复键）必须报冲突键并中断，不静默盖章。"""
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
    """非 1061/1062 的异常原样抛出（不把别的问题当幂等）。"""
    from src.domains.mgmt.migrations.binding_repair import create_unique_index
    boom = Exception(1146, "Table 'x' doesn't exist")
    cur = _Cursor(conn.cursor(), "CREATE UNIQUE INDEX", boom)
    with pytest.raises(Exception) as ei:
        create_unique_index(cur, "uq_any", "CREATE UNIQUE INDEX uq_any ON t(a)")
    assert not isinstance(ei.value, RuntimeError)
    assert ei.value.args[0] == 1146