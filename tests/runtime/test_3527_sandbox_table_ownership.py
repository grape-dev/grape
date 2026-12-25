import contextlib

import pytest

from src.api import db_setup
from src.domains.runtime.routes import runtime as rt


class _Cursor:
    def __init__(self, sink):
        self._sink = sink

    def execute(self, sql, params=()):
        self._sink.append((sql, params))
        return self

    def fetchall(self):
        return []

    def fetchone(self):
        return None


class _DB:
    def __init__(self, sink):
        self._sink = sink
        self.committed = False

    def cursor(self):
        return _Cursor(self._sink)

    def commit(self):
        self.committed = True


def test_control_tables_no_longer_define_cloud_sandboxes():
    names = [name for name, _ddl in db_setup._SANDBOX_CONTROL_TABLES]
    assert "grape_t_cloud_sandboxes" not in names
    assert "grape_t_sandbox_templates" in names
    assert "grape_t_sandbox_provider_config" in names


def test_202611110007_declares_mgmt_domain_and_keeps_column_repair():
    by_version = {m.version: m for m in db_setup._MIGRATIONS}
    assert by_version["202611110007"].domains == ("mgmt",)

    import inspect

    body = inspect.getsource(db_setup._migration_sandbox_control_plane_schema)
    assert '_ensure_column(c, "runtime_credentials", "cred_type"' in body
    assert '_ensure_column(c, "agent_runtimes", "runtime_type"' in body
    assert "_owned_skip(_name" in body


def test_migration_never_creates_cloud_sandboxes_even_without_guard(monkeypatch):
    sink = []
    monkeypatch.setattr(db_setup, "db", _DB(sink))
    monkeypatch.setattr(db_setup, "db_lock", contextlib.nullcontext())
    monkeypatch.setattr(db_setup, "_owned_skip", lambda table, what="": False)
    ensured = []
    monkeypatch.setattr(
        db_setup, "_ensure_column",
        lambda c, table, col, ddl, **kw: ensured.append((table, col)))

    db_setup._migration_sandbox_control_plane_schema()

    ddl = [sql for sql, _params in sink if "CREATE TABLE" in sql]
    assert ddl, "同组 mgmt 表仍应建表"
    assert all("grape_t_cloud_sandboxes" not in sql for sql in ddl)
    assert any("grape_t_sandbox_templates" in sql for sql in ddl)
    assert ("runtime_credentials", "cred_type") in ensured
    assert ("agent_runtimes", "runtime_type") in ensured


def test_ensure_cloud_sandboxes_skips_on_non_owner_domain(monkeypatch):
    from src.kernel import table_ownership as own
    from src.kernel import session_manager as sm
    from src.domains.runtime.migrations import ensure_cloud_sandboxes_table as mig

    monkeypatch.setattr(own, "should_skip", lambda table: True)
    sink = []
    monkeypatch.setattr(sm, "db", _DB(sink))
    monkeypatch.setattr(sm, "db_lock", contextlib.nullcontext())

    mig.ensure_cloud_sandboxes_table()

    assert sink == []
    assert mig.MIGRATION["domains"] == ("runtime",)


def test_missing_owner_alerts_only_when_multi_db(monkeypatch):
    from src.kernel import db_registry

    monkeypatch.setattr(db_registry, "lib_enabled", lambda: True)
    monkeypatch.delenv("GRAPE_MIGRATION_OWNER", raising=False)
    monkeypatch.delenv("GRAPE_SERVICE_NAME", raising=False)
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "server")
    messages = []
    monkeypatch.setattr(db_setup.log, "error", lambda msg, *a, **k: messages.append(msg))

    db_setup._warn_missing_migration_owner_if_multi_db("pending")
    assert messages and "[migration-guard]" in messages[0]
    assert "GRAPE_MIGRATION_OWNER" in messages[0]
    assert "不筛域" in messages[0]

    messages.clear()
    db_setup._warn_missing_migration_owner_if_multi_db("domain")
    assert messages and "[migration-guard]" in messages[0]
    assert "未执行任何域迁移" in messages[0]
    assert "不筛域" not in messages[0]

    messages.clear()
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "worker")
    db_setup._warn_missing_migration_owner_if_multi_db("pending")
    db_setup._warn_missing_migration_owner_if_multi_db("domain")
    assert messages == [], "worker 与 event 共库，owner 为空属正常"

    messages.clear()
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "server")
    monkeypatch.setenv("GRAPE_MIGRATION_OWNER", "mgmt")
    db_setup._warn_missing_migration_owner_if_multi_db("pending")
    db_setup._warn_missing_migration_owner_if_multi_db("domain")
    assert messages == []

    messages.clear()
    monkeypatch.delenv("GRAPE_MIGRATION_OWNER", raising=False)
    monkeypatch.setattr(db_registry, "lib_enabled", lambda: False)
    db_setup._warn_missing_migration_owner_if_multi_db("pending")
    db_setup._warn_missing_migration_owner_if_multi_db("domain")
    assert messages == [], "单库部署不筛域，无需告警"


def test_migration_entries_wire_owner_guard_by_call_site(monkeypatch):
    calls = []
    monkeypatch.setattr(
        db_setup, "_warn_missing_migration_owner_if_multi_db",
        lambda call_site="pending": calls.append(call_site))
    monkeypatch.setattr(db_setup, "_ensure_migration_session_lock_timeout", lambda: None)
    monkeypatch.setattr(db_setup, "_run_migrations_with_conn", lambda conn, **kw: None)
    monkeypatch.setattr(db_setup, "_backfill_missing_migration_reports", lambda: None)
    db_setup.run_pending_migrations()
    assert calls == ["pending"]

    calls.clear()
    monkeypatch.delenv("GRAPE_MIGRATION_OWNER", raising=False)
    db_setup.run_domain_migrations()
    assert calls == ["domain"]


def test_list_endpoint_prefers_runtime_domain(monkeypatch):
    calls = []

    def fake(sql, params=(), domains=("runtime", "mgmt")):
        calls.append(domains)
        return [(0,)] if "COUNT(*)" in sql else []

    monkeypatch.setattr(rt, "_fetch_across_domains", fake)
    out = rt.runtime_list_cloud_sandboxes(user={"auth_type": "api_key", "id": "1"})

    assert out["total"] == 0
    assert calls, "列表端点必须经域解析读沙箱表"
    assert all(domains == ("runtime",) for domains in calls), (
        "A14 取代 #3527：读桥退役，沙箱表读必须 runtime 单源")


def test_kill_reads_across_domains_runtime_first(monkeypatch):
    seen = []

    def fake(sql, params=(), domains=("runtime",)):
        seen.append(domains)
        return [], domains[0]

    monkeypatch.setattr(rt, "_fetch_across_domains_with_hit", fake)
    with pytest.raises(Exception) as exc:
        rt.runtime_kill_cloud_sandbox("sbx-1", user={"auth_type": "api_key", "id": "1"})

    assert getattr(exc.value, "status_code", None) == 404
    assert seen == [("runtime",)], "A14 取代 #3527：kill 读必须 runtime 单源"


class _FakeProvider:

    def kill_sandbox(self, sandbox_id):
        return True


def _patch_kill_env(monkeypatch, hit_domain, write_results):
    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit",
        lambda sql, params=(), domains=("runtime",):
            ([("prov", "running", "", None)], "runtime"))
    writes = []

    def fake_write(domain, sandbox_id, now_iso):
        writes.append(domain)
        return write_results.pop(0) if write_results else 1

    monkeypatch.setattr(rt, "_mark_sandbox_killed_on_domain", fake_write)
    from src.domains.runtime.agents.sandbox import backends as _bk
    monkeypatch.setattr(
        _bk, "default_registry",
        lambda: {"prov": lambda *a, **kw: _FakeProvider()})
    return writes


def test_kill_write_targets_owner_domain(monkeypatch):
    writes = _patch_kill_env(monkeypatch, "runtime", [1])

    out = rt.runtime_kill_cloud_sandbox("sbx-1", user={"auth_type": "api_key", "id": "1"})

    assert out == {"status": "killed"}
    assert writes == ["runtime"], "A14：kill 写必须 runtime 单源，不随读命中域漂移"


def test_kill_write_never_falls_back_to_other_domain(monkeypatch):
    writes = _patch_kill_env(monkeypatch, "runtime", [0])

    with pytest.raises(Exception) as exc:
        rt.runtime_kill_cloud_sandbox("sbx-1", user={"auth_type": "api_key", "id": "1"})

    assert getattr(exc.value, "status_code", None) == 500
    assert writes == ["runtime"], "A14：0 行必须显式失败，禁止跨域补写"


def test_kill_reports_visible_error_when_ledger_update_misses(monkeypatch):
    writes = _patch_kill_env(monkeypatch, "runtime", [0])

    with pytest.raises(Exception) as exc:
        rt.runtime_kill_cloud_sandbox("sbx-1", user={"auth_type": "api_key", "id": "1"})

    assert getattr(exc.value, "status_code", None) == 500
    detail = getattr(exc.value, "detail", {}) or {}
    assert "ledger row update failed" in detail.get("message", "")
    assert writes == ["runtime"], "A14：单源单次尝试，失败可见"


class _KillWriteCursor:
    def __init__(self, rowcount=None):
        self.executed = []
        self.closed = False
        if rowcount is not None:
            self.rowcount = rowcount

    def execute(self, sql, params=()):
        self.executed.append((sql, params))

    def close(self):
        self.closed = True


class _KillWriteConn:
    def __init__(self, rowcount=None):
        self.cur = _KillWriteCursor(rowcount)
        self.closed = False
        self.committed = False

    def commit(self):
        self.committed = True

    def cursor(self):
        return self.cur

    def close(self):
        self.closed = True


def test_kill_write_uses_dedicated_connection_and_closes(monkeypatch):
    from src.kernel import db_registry as dbr

    conn = _KillWriteConn(rowcount=1)
    seen = []

    def fake_new_connection(domain, autocommit=True):
        seen.append((domain, autocommit))
        return conn

    monkeypatch.setattr(dbr, "new_connection", fake_new_connection)

    assert rt._mark_sandbox_killed_on_domain("runtime", "sbx-1", "now") == 1
    assert seen == [("runtime", True)]
    assert conn.closed and conn.cur.closed
    assert "UPDATE grape_t_cloud_sandboxes" in conn.cur.executed[0][0]


def test_kill_write_unknown_rowcount_is_not_success(monkeypatch):
    from src.kernel import db_registry as dbr

    conn = _KillWriteConn(rowcount=None)
    monkeypatch.setattr(dbr, "new_connection", lambda *a, **k: conn)

    assert rt._mark_sandbox_killed_on_domain("runtime", "sbx-1", "now") == 0


def test_kill_write_falls_back_to_process_db_without_own_dsn(monkeypatch):
    from src.kernel import db_registry as dbr
    from src.kernel import session_manager as sm

    conn = _KillWriteConn(rowcount=1)

    def no_dsn(*_a, **_kw):
        raise RuntimeError("domain has no own DSN")

    monkeypatch.setattr(dbr, "new_connection", no_dsn)
    monkeypatch.setattr(sm, "db", conn)
    monkeypatch.setattr(sm, "db_lock", contextlib.nullcontext())

    assert rt._mark_sandbox_killed_on_domain("mgmt", "sbx-1", "now") == 1
    assert conn.cur.executed, "必须向进程主库发出 UPDATE"
