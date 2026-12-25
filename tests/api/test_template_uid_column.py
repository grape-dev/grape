import sqlite3

import pytest



def _fn_source(mig) -> str:
    import inspect, re
    src = inspect.getsource(mig.fn)
    m = re.search(r"lambda:\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(", src)
    if m:
        import src.api.db_setup as _db
        return inspect.getsource(getattr(_db, m.group(1)))
    return src

class TestTemplateUidColumn:
    def _ddl(self):
        from src.api import db_setup
        return dict(db_setup._SANDBOX_CONTROL_TABLES)["grape_t_sandbox_templates"]

    def test_new_ddl_has_template_uid(self):
        ddl = self._ddl().lower()
        assert "template_uid" in ddl, "grape_t_sandbox_templates DDL 缺 template_uid 列"

    def test_migration_registered(self):
        from src.api import db_setup
        migs = [m for m in db_setup._MIGRATIONS
                if getattr(m, "name", "") == "issue-sandbox-control-plane-schema"]
        assert migs, "issue-sandbox-control-plane-schema 迁移未注册（template_uid 列承载者）"
        assert migs[0].kind == "safe"
        assert callable(migs[0].fn)

    def test_migration_fn_body(self):
        from src.api import db_setup
        migs = [m for m in db_setup._MIGRATIONS
                if getattr(m, "name", "") == "issue-sandbox-control-plane-schema"]
        assert migs, "迁移未注册"
        src = _fn_source(migs[0])
        assert "_SANDBOX_CONTROL_TABLES" in src, "迁移 fn 未走 _SANDBOX_CONTROL_TABLES 建表"
        from src.api import db_setup as _dbs
        _ddl = dict(_dbs._SANDBOX_CONTROL_TABLES)["grape_t_sandbox_templates"]
        assert "template_uid" in _ddl, "控制面 DDL 缺 template_uid 列"
        assert ("IF NOT EXISTS" in _ddl or "_ensure_column" in src), "缺幂等手段（两跑不能重发 uid）"


class TestCredentialUidColumn:

    def test_new_ddl_has_credential_uid(self):
        from src.api import db_setup
        ddl = dict(db_setup._NEW_TABLES)["runtime_credentials"].lower()
        assert "credential_uid" in ddl, "runtime_credentials DDL 缺 credential_uid 列"

    def test_migration_registered(self):
        from src.api import db_setup
        migs = [m for m in db_setup._MIGRATIONS
                if getattr(m, "name", "") == "issue-646-add-uid-columns"]
        assert migs, "issue-646-add-uid-columns 迁移未注册（credential_uid 列承载者，Issue #646）"
        assert migs[0].kind == "safe"

    def test_whoami_has_credential_uid_no_server_instance(self):
        import inspect
        from src.domains.runtime.routes import runtime as rt
        src = inspect.getsource(rt.runtime_whoami)
        assert '"credential_uid"' in src, "whoami 缺 credential_uid 出口"
        assert '"server_instance"' not in src, "whoami 仍返回 server_instance 字段"
        assert "get_server_instance" not in src, "whoami 仍调用 get_server_instance"
