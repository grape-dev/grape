import importlib
import sqlite3

import pytest


def _fresh_conn_with_table(conn_sqlite: sqlite3.Connection):
    c = conn_sqlite.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS grape_t_sandbox_provider_config (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform VARCHAR(64) NOT NULL DEFAULT '',
            endpoint VARCHAR(512) NOT NULL DEFAULT '',
            api_key_enc TEXT,
            extra_config TEXT,
            enabled INTEGER DEFAULT 1,
            max_sandboxes INTEGER DEFAULT 10,
            runtime_credential_id INTEGER NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_by VARCHAR(64) DEFAULT ''
        )
    """)
    conn_sqlite.commit()
    return conn_sqlite



def _fn_source(mig) -> str:
    import inspect, re
    src = inspect.getsource(mig.fn)
    m = re.search(r"lambda:\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(", src)
    if m:
        import src.api.db_setup as _db
        return inspect.getsource(getattr(_db, m.group(1)))
    return src

class TestProviderUidColumn:
    def _ddl(self):
        from src.api import db_setup
        return dict(db_setup._SANDBOX_CONTROL_TABLES)["grape_t_sandbox_provider_config"]

    def test_new_ddl_has_provider_uid(self):
        ddl = self._ddl().lower()
        assert "provider_uid" in ddl, "grape_t_sandbox_provider_config DDL 缺 provider_uid 列"

    def test_migration_registered(self):
        from src.api import db_setup
        migs = [m for m in db_setup._MIGRATIONS
                if getattr(m, "name", "") == "issue-sandbox-control-plane-schema"]
        assert migs, "issue-sandbox-control-plane-schema 迁移未注册（provider_uid 列承载者）"
        assert migs[0].kind == "safe"
        assert callable(migs[0].fn)

    def test_uuid_shape(self):
        from src.kernel.sandbox_uid import new_provider_uid, is_uid_str
        for _ in range(3):
            u = new_provider_uid()
            assert is_uid_str(u), f"new_provider_uid 输出非法: {u}"
            assert u[14] == "4", f"非 UUIDv4: {u}"

    def test_migration_fn_body(self):
        from src.api import db_setup
        migs = [m for m in db_setup._MIGRATIONS
                if getattr(m, "name", "") == "issue-sandbox-control-plane-schema"]
        assert migs, "迁移未注册"
        src = _fn_source(migs[0])
        assert "_SANDBOX_CONTROL_TABLES" in src, "迁移 fn 未走 _SANDBOX_CONTROL_TABLES 建表"
        from src.api import db_setup as _dbs
        _ddl = dict(_dbs._SANDBOX_CONTROL_TABLES)["grape_t_sandbox_provider_config"]
        assert "provider_uid" in _ddl, "控制面 DDL 缺 provider_uid 列"
        assert ("IF NOT EXISTS" in _ddl or "_ensure_column" in src), "缺幂等手段（两跑不能重发 uid）"
