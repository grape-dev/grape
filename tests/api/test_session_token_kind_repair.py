import pytest

from tests.mock_db import MockDB


def _view_mock(monkeypatch, db_setup, table_type="VIEW", cols=("id", "session_key")):
    mdb = MockDB()
    mdb.register("PRAGMA table_info", [(i, c) for i, c in enumerate(cols)])
    mdb.register("information_schema.tables", [(table_type,)])
    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True)
    return mdb.cursor()


class TestEnsureColumnViewGuard:
    def _m(self):
        from src.api import db_setup
        return db_setup

    def test_non_owner_view_raises_and_does_not_alter(self, monkeypatch):
        m = self._m()
        c = _view_mock(monkeypatch, m, "VIEW")
        with pytest.raises(m._NonOwnerObject) as ei:
            m._ensure_column(c, "session_api_tokens", "kind",
                             "VARCHAR(16) NOT NULL DEFAULT 'worker'", strict=True)
        assert "视图" in str(ei.value)
        assert not any("ALTER TABLE" in sql for sql, _ in c.queries), c.queries

    def test_base_table_still_alters(self, monkeypatch):
        m = self._m()
        c = _view_mock(monkeypatch, m, "BASE TABLE")
        m._ensure_column(c, "session_api_tokens", "kind",
                         "VARCHAR(16) NOT NULL DEFAULT 'worker'", strict=True)
        alters = [sql for sql, _ in c.queries if "ALTER TABLE" in sql]
        assert alters and "ADD COLUMN `kind`" in alters[0]
        assert "ALGORITHM=INSTANT" in alters[0]

    def test_column_already_present_is_idempotent(self, monkeypatch):
        m = self._m()
        c = _view_mock(monkeypatch, m, "VIEW", cols=("id", "session_key", "kind"))
        m._ensure_column(c, "session_api_tokens", "kind",
                         "VARCHAR(16) NOT NULL DEFAULT 'worker'", strict=True)
        assert not any("ALTER TABLE" in sql for sql, _ in c.queries)


class TestRepairMigrationsRegistered:
    def _registry(self):
        from src.api import db_setup
        return {m.version: m for m in db_setup._MIGRATIONS}

    def test_session_token_kind_repair_registered(self):
        reg = self._registry()
        assert "202611160006" in reg, "缺 repair-session-token-kind-v1（历史库已盖章不会重试）"
        assert reg["202611160006"].name == "repair-session-token-kind-v1"
        assert reg["202611160006"].fn is not None

    def test_task_messages_actor_repair_registered(self):
        reg = self._registry()
        assert "202611160007" in reg
        assert reg["202611160007"].name == "repair-task-messages-actor-v1"

    def test_takeover_migration_uses_strict(self):
        import inspect
        from src.api import db_setup
        src = inspect.getsource(db_setup._fn_takeover_schema_v1)
        assert src.count("strict=True") >= 5, "takeover 补列必须全部 strict=True"

    def test_index_ddl_has_text_prefix_on_mysql(self):
        import inspect
        from src.api import db_setup
        src = inspect.getsource(db_setup._fn_takeover_schema_v1)
        assert "session_key(64)" in src
