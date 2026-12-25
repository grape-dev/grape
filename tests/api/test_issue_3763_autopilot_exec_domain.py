import contextlib
import json
import re
import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_NAME = "create-autopilot-executions-table"
MIGRATION_VERSION = "202611240003"


def _migration():
    from src.api import db_setup

    found = [m for m in db_setup._MIGRATIONS if m.name == MIGRATION_NAME]
    assert len(found) == 1, f"迁移 {MIGRATION_NAME} 应恰好登记一次，实际 {len(found)} 次"
    return found[0]


def _ownership() -> dict:
    return json.loads(
        (ROOT / "configs" / "table_ownership.json").read_text(encoding="utf-8")
    )["tables"]


def test_autopilot_executions_owned_by_runtime():
    assert _ownership().get("autopilot_executions") == "runtime"


def test_migration_registered_for_runtime_domain_only():
    from src.api import db_setup

    mig = _migration()
    assert mig.name == MIGRATION_NAME
    assert mig.version == MIGRATION_VERSION, (
        f"迁移版本号应为 {MIGRATION_VERSION}（202611230003 已被基线 #3800 占用），实际 {mig.version}")
    assert mig.domains == ("runtime",)
    assert "CREATE TABLE IF NOT EXISTS autopilot_executions" in db_setup._AUTOPILOT_EXECUTIONS_DDL
    body = __import__("inspect").getsource(mig.fn)
    assert '_migration_conn("runtime")' in body
    assert 'CREATE INDEX IF NOT EXISTS idx_autopilot_exec_task' in body


def test_migration_is_idempotent_on_sqlite(monkeypatch):
    from src.api import db_setup

    conn = sqlite3.connect(":memory:")
    try:
        monkeypatch.setattr(db_setup, "_migration_conn",
                            lambda domain, default=None: conn)
        monkeypatch.setattr(db_setup, "db", conn)

        mig = _migration()
        mig.fn()
        mig.fn()

        c = conn.cursor()
        cols = {r[1] for r in c.execute("PRAGMA table_info(autopilot_executions)").fetchall()}
        assert {"agent_task_id", "params_json", "notified", "findings_json"} <= cols
        idx = {r[1] for r in c.execute("PRAGMA index_list(autopilot_executions)").fetchall()}
        assert {"idx_autopilot_exec_task", "idx_autopilot_exec_status",
                "idx_ap_exec_agent_task"} <= idx
    finally:
        conn.close()


def test_migration_post_check_blocks_stamp_when_table_missing(monkeypatch):
    from src.api import db_setup

    conn = sqlite3.connect(":memory:")
    try:
        monkeypatch.setattr(db_setup, "_migration_conn",
                            lambda domain, default=None: conn)
        monkeypatch.setattr(db_setup, "db", conn)
        monkeypatch.setattr(db_setup, "_owned_skip",
                            lambda table, what="": True)

        mig = _migration()
        assert getattr(mig, "post_check", None) is not None

        mig.fn()
        with pytest.raises(RuntimeError):
            mig.post_check()

        monkeypatch.setattr(db_setup, "_owned_skip",
                            lambda table, what="": False)
        mig.fn()
        mig.post_check()
    finally:
        conn.close()


def test_mgmt_domain_has_no_direct_autopilot_executions_writes():
    write_re = re.compile(
        r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+`?autopilot_executions`?", re.I)
    hits = []
    for p in (ROOT / "src" / "domains" / "mgmt").rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        if write_re.search(p.read_text(encoding="utf-8", errors="ignore")):
            hits.append(str(p.relative_to(ROOT)))
    assert not hits, f"mgmt 域仍直接写 runtime 域表 autopilot_executions: {hits}"


def test_mgmt_cross_domain_write_routes_to_runtime_connection(monkeypatch):
    from src.domains.runtime import public as rt
    from src.kernel import db_registry

    seen = []

    class _Cur:
        rowcount = 1

        def execute(self, sql, args=None):
            seen.append((" ".join(sql.split()), args))
            return self

        def close(self):
            pass

    @contextlib.contextmanager
    def _cursor(domain):
        seen.append(("DOMAIN", domain))
        yield _Cur()

    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda _d: True)
    monkeypatch.setattr(db_registry, "route_of", lambda _d: "domain")
    monkeypatch.setattr(db_registry, "cursor", _cursor)

    assert rt.delete_autopilot_executions_by_task_any(42) == 1
    assert ("DOMAIN", "runtime") in seen, f"跨域写未走 runtime 域连接: {seen}"
    assert any(
        sql.startswith("DELETE FROM autopilot_executions") and args == (42,)
        for sql, args in (s for s in seen if s[0] != "DOMAIN"))

class _MySQLFakeCursor:

    def __init__(self, existing_cols):
        self.existing_cols = list(existing_cols)
        self.statements = []
        self.succeeded = []
        self._rows = []

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        upper = " ".join(sql.split()).upper()
        if upper.startswith("SELECT 1 FROM INFORMATION_SCHEMA.TABLES"):
            self._rows = [(1,)]
        elif upper.startswith("PRAGMA TABLE_INFO"):
            self._rows = [
                (i, name, "TEXT", 0, None, 0)
                for i, name in enumerate(self.existing_cols)
            ]
        elif upper.startswith("SELECT TABLE_TYPE"):
            self._rows = [("BASE TABLE",)]
        elif upper.startswith("ALTER TABLE") and re.search(
                r"(?:MEDIUM|LONG)?TEXT\s+DEFAULT\s+''", sql, re.I):
            raise RuntimeError(
                "(1845) ALGORITHM=INSTANT is not supported. Reason: DEFAULT is not allowed")
        else:
            self._rows = []
        self.succeeded.append(sql)
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def close(self):
        pass

    def alt(self, only_succeeded=False):
        src = self.succeeded if only_succeeded else [s for s, _ in self.statements]
        return [s for s in src if " ".join(s.split()).upper().startswith("ALTER TABLE")]


def test_migration_adds_missing_columns_on_mysql_without_recreating_table(monkeypatch):
    from src.api import db_setup

    cur = _MySQLFakeCursor(existing_cols=("id", "task_id", "status"))

    class _FakeConn:
        def cursor(self):
            return cur

        def commit(self):
            pass

    conn = _FakeConn()
    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True)
    monkeypatch.setattr(db_setup, "_migration_conn", lambda domain, default=None: conn)
    monkeypatch.setattr(db_setup, "db", conn)

    mig = _migration()
    mig.fn()

    assert not any("CREATE TABLE" in s.upper() for s, _ in cur.statements), cur.statements
    attempts = cur.alt()
    for col in ("agent_type", "findings_json", "agent_task_id", "params_json", "notified"):
        assert any(f"ADD COLUMN `{col}`" in s for s in attempts), (col, attempts)

    assert all("ALGORITHM=" in s for s in attempts), attempts

    ok = cur.alt(only_succeeded=True)
    for col in ("agent_type", "findings_json", "params_json"):
        assert any(f"`{col}`" in s and "DEFAULT" not in s for s in ok), (col, ok)
    assert any("`agent_task_id`" in s for s in ok), ok

    assert any("CREATE INDEX IF NOT EXISTS idx_autopilot_exec_task" in s
               for s in cur.succeeded), cur.succeeded
