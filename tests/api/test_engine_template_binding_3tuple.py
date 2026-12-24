import sqlite3

import pytest


def _binding_ddl():
    from src.api import db_setup
    for attr in dir(db_setup):
        val = getattr(db_setup, attr, None)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, tuple) and len(item) == 2 and item[0] == "grape_t_engine_template_binding":
                    return item[1]
    return None


def test_binding_ddl_is_3tuple_unique():
    ddl = _binding_ddl()
    assert ddl, "grape_t_engine_template_binding 建表 DDL 不在 _TABLES"
    assert "UNIQUE(provider_id, engine_type, template_id)" in ddl, \
        "spec B1：唯一约束必须是三元组 (provider_id, engine_type, template_id)"
    import re
    narrow = re.search(r"UNIQUE\(provider_id,\s*engine_type\)(?!\s*,\s*template_id)", ddl)
    assert not narrow, "旧窄 UNIQUE(provider_id, engine_type) 残留——同引擎多模板仍会被 DB 拒绝"


def test_migration_sqlite_safe_skip(tmp_path):
    from src.api import db_setup
    c = sqlite3.connect(str(tmp_path / "mig.db"))
    c.executescript("""
    CREATE TABLE grape_t_engine_template_binding (
        id INTEGER PRIMARY KEY, provider_id INTEGER NOT NULL,
        engine_type VARCHAR(64) NOT NULL, template_id INTEGER NOT NULL,
        status VARCHAR(32) DEFAULT '', engine_version VARCHAR(64) DEFAULT '',
        created_at VARCHAR(64) NOT NULL, updated_at VARCHAR(64) NOT NULL,
        UNIQUE(provider_id, engine_type, template_id)
    );
    """)
    rep = db_setup._migration_engine_template_binding_widen(conn=c)
    assert rep["action"] == "skipped", rep
    assert "information_schema" in rep["detail"] or "already" in rep["detail"], rep
    c.close()


def test_handler_upsert_matches_3tuple():
    import inspect
    from src.domains.runtime.routes import runtime as rt
    src = inspect.getsource(rt.sandbox_provider_report)
    assert "SELECT id FROM grape_t_engine_template_binding WHERE provider_id=? AND engine_type=? AND template_id=?" in src
