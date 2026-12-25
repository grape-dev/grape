import ast
import os
import re
import uuid
from pathlib import Path

import pytest

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

from src.kernel.persistence import credential_usage_log as _cul
from src.kernel.persistence.credential_usage_log import (
    core_table, ensure_table, list_by_credential, log_usage)
from src.kernel.session_manager import db, db_lock

_MODULE_SRC = Path(_cul.__file__)


def _audit_row(rid: str) -> dict:
    return {"id": rid, "credential_id": "cred_x", "credential_kind": "user_credentials",
            "user_id": 7, "repo_key": "gitcode:org/repo", "initiating_actor_id": 1,
            "executor_context": "task", "operation": "token_fetch",
            "created_at": "2026-11-11T00:00:00Z"}


class TestCredentialUsageLog:
    def test_uc30_1_schema_columns(self):
        cols = {r[1] for r in db.execute(
            "PRAGMA table_info(grape_t_credential_usage_log)").fetchall()}
        for must in ("id", "credential_id", "credential_kind", "user_id",
                     "initiating_actor_id", "executor_context", "created_at"):
            assert must in cols, f"缺列 {must}"

    def test_uc30_2_no_fk_cascade_keeps_history(self):
        ensure_table()
        rid = log_usage("s126_deleted_cred", 77, executor_context="task", flush=True)
        assert rid
        assert list_by_credential("s126_deleted_cred"), "审计行丢失"
        ddl = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='grape_t_credential_usage_log'").fetchone()[0]
        assert "FOREIGN KEY" not in ddl.upper(), "审计表出现外键（级联删除会毁审计历史）"

    def test_uc30_6_uuid_user_text_columns(self):
        from src.kernel.id_gen import uuid7_str
        ensure_table()
        ddl = _MODULE_SRC.read_text(encoding="utf-8")
        assert re.search(r"user_id\s+TEXT\s+NOT NULL", ddl), "user_id 列声明须 TEXT"
        assert re.search(r"initiating_actor_id\s+TEXT\s+DEFAULT", ddl), \
            "initiating_actor_id 列声明须 TEXT"
        uid, actor = uuid7_str(), uuid7_str()
        rid = log_usage(uuid7_str(), uid, credential_kind="user_credentials",
                        initiating_actor_id=actor, executor_context="manual", flush=True)
        row = db.execute(
            "SELECT user_id, initiating_actor_id FROM grape_t_credential_usage_log WHERE id=?",
            (rid,)).fetchone()
        assert row == (uid, actor), f"UUID 归属者/触发者写读不一致: {row}"
        rid2 = log_usage(uuid7_str(), 42, initiating_actor_id=0, executor_context="task", flush=True)
        row2 = db.execute(
            "SELECT user_id FROM grape_t_credential_usage_log WHERE id=?", (rid2,)).fetchone()
        assert row2 is not None and str(row2[0]) == "42"

    def test_uc30_3_append_only_no_update_api(self):
        src = _MODULE_SRC.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                assert not re.match(r"(update|delete)_", node.name), \
                    f"审计模块出现修改类 API: {node.name}"
        assert ".update()" not in src and ".delete()" not in src

    def test_uc30_4_stamped_migration_registered(self):
        from src.api.db_setup import _MIGRATIONS
        mig = [m for m in _MIGRATIONS if m.name == "create-credential-usage-log-table"]
        assert mig, "盖章迁移未注册"
        assert mig[0].kind == "safe" and mig[0].version == "202611140001"

    def test_uc30_5_core_insert_and_query_roundtrip(self):
        cred = "s126_rt_" + uuid.uuid4().hex[:8]
        rid = log_usage(cred, 424242, credential_kind="user_credentials",
                        initiating_actor_id=1, executor_context="chat",
                        operation="token_fetch", flush=True)
        assert rid and len(rid) == 36
        rows = list_by_credential(cred)
        assert len(rows) == 1
        r = rows[0]
        assert (r["credential_kind"], r["user_id"], r["initiating_actor_id"],
                r["executor_context"]) == ("user_credentials", "424242", "1", "chat")
        log_usage(cred, 424242, operation="second", flush=True)
        assert len(list_by_credential(cred)) == 2

    def test_uc30_7_flush_batch_mysql_dispatch_no_bare_sqlite(self, monkeypatch):
        import contextlib
        import sqlite3 as _sq
        import src.kernel.db_registry as _reg
        import src.kernel.session_manager as _sm
        from src.kernel.persistence.credential_usage_log import _flush_batch

        def _forbidden(*_a, **_kw):
            raise AssertionError(
                "BLK-1 violation: bare sqlite3.connect in audit flush")
        monkeypatch.setattr(_sq, "connect", _forbidden)

        calls: dict = {}

        class _FakeCursor:
            def executemany(self, sql, rows):
                calls["sql"] = sql
                calls["rows"] = [tuple(r) for r in rows]
                return len(calls["rows"])

        @contextlib.contextmanager
        def _cursor(domain):
            assert domain == "runtime", domain
            yield _FakeCursor()

        class _NoFallbackDB:
            def __getattr__(self, item):
                raise AssertionError(f"unexpected process-db access: {item}")

        monkeypatch.setattr(_reg, "uses_own_dsn", lambda _d: True)
        monkeypatch.setattr(_reg, "route_of", lambda _d: "domain")
        monkeypatch.setattr(_reg, "cursor", _cursor)
        monkeypatch.setattr(_sm, "db", _NoFallbackDB())

        rid = str(uuid.uuid4())
        _flush_batch([_audit_row(rid)])

        assert calls["sql"].startswith("INSERT INTO grape_t_credential_usage_log"), \
            calls.get("sql")
        assert calls["sql"].count("?") == 9, calls["sql"]
        assert len(calls["rows"]) == 1
        assert calls["rows"][0][0] == rid
        assert calls["rows"][0][1] == "cred_x"
        assert calls["rows"][0][4] == "gitcode:org/repo"

    def test_uc30_7_flush_batch_single_db_fallback_commits(self, monkeypatch):
        import contextlib
        import sqlite3 as _sq
        import src.kernel.db_registry as _reg
        import src.kernel.session_manager as _sm
        from src.kernel.persistence.credential_usage_log import _flush_batch

        def _forbidden(*_a, **_kw):
            raise AssertionError(
                "BLK-1 violation: bare sqlite3.connect in audit flush")
        monkeypatch.setattr(_sq, "connect", _forbidden)

        calls: dict = {}

        class _FakeCursor:
            def executemany(self, sql, rows):
                calls["sql"] = sql
                calls["rows"] = [tuple(r) for r in rows]
                return len(calls["rows"])

        class _FakeProcDB:
            def cursor(self):
                return _FakeCursor()

            def commit(self):
                calls["commit"] = True

        @contextlib.contextmanager
        def _no_domain_cursor(domain):
            raise AssertionError(f"unexpected own-DSN cursor: {domain}")
            yield

        monkeypatch.setattr(_reg, "uses_own_dsn", lambda _d: False)
        monkeypatch.setattr(_reg, "cursor", _no_domain_cursor)
        monkeypatch.setattr(_sm, "db", _FakeProcDB())

        rid = str(uuid.uuid4())
        _flush_batch([_audit_row(rid)])

        assert calls["sql"].startswith("INSERT INTO grape_t_credential_usage_log"), \
            calls.get("sql")
        assert len(calls["rows"]) == 1 and calls["rows"][0][0] == rid
        assert calls.get("commit") is True, "单库回落路径未提交，审计行会丢在未提交事务里"
